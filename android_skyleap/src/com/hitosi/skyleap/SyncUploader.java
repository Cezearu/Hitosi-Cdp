package com.hitosi.skyleap;

import android.util.Base64;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.zip.GZIPOutputStream;

import javax.net.ssl.HostnameVerifier;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManager;
import javax.net.ssl.TrustManagerFactory;
import javax.net.ssl.X509TrustManager;

/**
 * Public-IP / LAN HTTPS uploader with scoped SHA-256 certificate pinning
 * (trusts system CAs OR the user's self-signed cezearu.top certificate)
 * and gzip compression. Never alters global WebView SSL verification.
 */
public final class SyncUploader {
    public interface ResultCallback {
        void onResult(boolean ok, String summary);
    }

    private final HitosiConfig config;
    private final BattleRecordStore store;
    private final ExecutorService executor = Executors.newSingleThreadExecutor(r -> {
        Thread t = new Thread(r, "hitosi-sync-uploader");
        t.setDaemon(true);
        return t;
    });
    private final AtomicBoolean uploading = new AtomicBoolean(false);
    private volatile String lastSyncSummary = "尚未同步";

    public SyncUploader(HitosiConfig config, BattleRecordStore store) {
        this.config = config;
        this.store = store;
    }

    public boolean isUploading() { return uploading.get(); }
    public String getLastSyncSummary() { return lastSyncSummary; }

    public void pingAsync(ResultCallback cb) {
        executor.execute(() -> {
            List<String> urls = candidateBaseUrls();
            if (urls.isEmpty()) {
                cb.onResult(false, "未配置服务器地址");
                return;
            }
            String lastErr = "连接失败";
            for (String base : urls) {
                long t0 = System.currentTimeMillis();
                try {
                    HttpResp resp = sendRequest(base + "/api/hitosi/ping", "GET", null, false);
                    long ms = System.currentTimeMillis() - t0;
                    if (resp.code == 200) {
                        cb.onResult(true, "连接成功 (" + ms + "ms) → " + base);
                        return;
                    }
                    lastErr = "HTTP " + resp.code + " (" + base + "): " + shortBody(resp.body);
                } catch (Throwable t) {
                    lastErr = base + " → " + shortErr(t);
                }
            }
            cb.onResult(false, lastErr);
        });
    }

    public void uploadRaidAsync(String raidId, ResultCallback cb) {
        executor.execute(() -> {
            File dir = store.getRecordDirByRaidId(raidId);
            if (dir == null || !dir.isDirectory()) {
                if (cb != null) cb.onResult(false, "未找到录像目录");
                return;
            }
            uploading.set(true);
            try {
                String res = uploadOneDir(dir);
                boolean ok = res.startsWith("OK:");
                lastSyncSummary = res;
                if (cb != null) cb.onResult(ok, res);
            } finally {
                uploading.set(false);
            }
        });
    }

    public void uploadAllPendingAsync(ResultCallback cb) {
        executor.execute(() -> {
            List<File> pending = store.listPendingRecordDirs();
            if (pending.isEmpty()) {
                lastSyncSummary = "无待同步录像";
                if (cb != null) cb.onResult(true, lastSyncSummary);
                return;
            }
            uploading.set(true);
            int okCount = 0;
            int failCount = 0;
            String lastErr = "";
            try {
                for (File dir : pending) {
                    String res = uploadOneDir(dir);
                    if (res.startsWith("OK:")) {
                        okCount++;
                    } else {
                        failCount++;
                        lastErr = res;
                    }
                }
                String summary = failCount == 0
                        ? ("同步完成：" + okCount + " 场已入库")
                        : ("成功 " + okCount + " / 失败 " + failCount + " (" + lastErr + ")");
                lastSyncSummary = summary;
                if (cb != null) cb.onResult(failCount == 0, summary);
            } finally {
                uploading.set(false);
            }
        });
    }

    private String uploadOneDir(File dir) {
        List<String> urls = candidateBaseUrls();
        if (urls.isEmpty()) {
            store.markSynced(dir, false, "未配置服务器地址");
            return "ERR: 未配置服务器地址";
        }
        try {
            File rawFile = new File(dir, "raw_packets.jsonl");
            if (!rawFile.isFile() || rawFile.length() == 0) {
                return "ERR: 空录像";
            }
            JSONObject meta = BattleRecordStore.readJsonObject(new File(dir, "meta.json"));
            if (meta == null) meta = new JSONObject();

            JSONObject body = new JSONObject();
            body.put("raid_id", meta.optString("raid_id", dir.getName()));
            body.put("quest_id", meta.optString("quest_id", ""));
            body.put("raid_kind", meta.optString("raid_kind", ""));
            body.put("boss_name", meta.optString("boss_name", ""));
            body.put("started_at", meta.optString("started_at", ""));
            body.put("forced_result", meta.optString("forced_result", ""));
            body.put("source", "skyleap");
            body.put("label", "SkyLeap");
            body.put("raw_packets_jsonl", BattleRecordStore.readFileText(rawFile));

            File deckFile = new File(dir, "deck_apis.json");
            if (deckFile.isFile() && deckFile.length() > 2) {
                try {
                    body.put("deck_apis", new JSONArray(BattleRecordStore.readFileText(deckFile)));
                } catch (Throwable ignored) {}
            }

            byte[] plainBytes = body.toString().getBytes(StandardCharsets.UTF_8);
            byte[] gzBytes = gzipBytes(plainBytes);

            String lastErr = "上传失败";
            for (String base : urls) {
                try {
                    HttpResp resp = sendRequest(base + "/api/hitosi/upload", "POST", gzBytes, true);
                    if (resp.code == 200) {
                        JSONObject rj = new JSONObject(resp.body);
                        if (rj.optBoolean("ok", false)) {
                            store.markSynced(dir, true, "");
                            return "OK: " + rj.optString("boss_name", dir.getName())
                                    + " (" + rj.optInt("total_turns", 0) + "T)";
                        }
                        lastErr = rj.optString("error", "server_rejected");
                    } else {
                        lastErr = "HTTP " + resp.code + ": " + shortBody(resp.body);
                    }
                } catch (Throwable t) {
                    lastErr = shortErr(t);
                }
            }
            store.markSynced(dir, false, lastErr);
            return "ERR: " + lastErr;
        } catch (Throwable t) {
            String err = shortErr(t);
            store.markSynced(dir, false, err);
            return "ERR: " + err;
        }
    }

    private List<String> candidateBaseUrls() {
        List<String> list = new ArrayList<>(2);
        String primary = config.getServerUrl();
        String lan = config.getLanFallbackUrl();
        if (!primary.isEmpty()) list.add(primary);
        if (!lan.isEmpty() && !lan.equals(primary)) list.add(lan);
        return list;
    }

    private static final class HttpResp {
        final int code;
        final String body;
        HttpResp(int code, String body) { this.code = code; this.body = body; }
    }

    private HttpResp sendRequest(String urlStr, String method, byte[] body, boolean isGzip) throws Exception {
        HttpURLConnection conn = (HttpURLConnection) new URL(urlStr).openConnection();
        try {
            if (conn instanceof HttpsURLConnection) {
                configurePinnedTls((HttpsURLConnection) conn, config.getPinnedCertSha256());
            }
            conn.setRequestMethod(method);
            conn.setConnectTimeout(10000);
            conn.setReadTimeout(25000);
            conn.setUseCaches(false);
            conn.setRequestProperty("Accept", "application/json");
            conn.setRequestProperty("User-Agent", "HitosiSkyLeap/1.0");

            String tok = config.getAuthToken();
            if (!tok.isEmpty()) {
                if (tok.contains(":")) {
                    String b64 = Base64.encodeToString(tok.getBytes(StandardCharsets.UTF_8), Base64.NO_WRAP);
                    conn.setRequestProperty("Authorization", "Basic " + b64);
                } else {
                    conn.setRequestProperty("X-Hitosi-Token", tok);
                    conn.setRequestProperty("Authorization", "Bearer " + tok);
                }
            }

            if (body != null) {
                conn.setDoOutput(true);
                conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                if (isGzip) {
                    conn.setRequestProperty("Content-Encoding", "gzip");
                }
                conn.setFixedLengthStreamingMode(body.length);
                try (OutputStream os = conn.getOutputStream()) {
                    os.write(body);
                    os.flush();
                }
            }

            int code = conn.getResponseCode();
            InputStream is = (code >= 200 && code < 400) ? conn.getInputStream() : conn.getErrorStream();
            String respBody = is == null ? "" : readAllUtf8(is);
            return new HttpResp(code, respBody);
        } finally {
            conn.disconnect();
        }
    }

    private static void configurePinnedTls(HttpsURLConnection conn, String pinnedSha256) throws Exception {
        TrustManagerFactory tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        tmf.init((KeyStore) null);
        X509TrustManager systemTm = null;
        for (TrustManager tm : tmf.getTrustManagers()) {
            if (tm instanceof X509TrustManager) {
                systemTm = (X509TrustManager) tm;
                break;
            }
        }
        final X509TrustManager defaultTm = systemTm;
        final String expectedHex = pinnedSha256 == null ? "" : pinnedSha256.trim().toLowerCase(Locale.US);

        X509TrustManager pinnedTm = new X509TrustManager() {
            @Override
            public void checkClientTrusted(X509Certificate[] chain, String authType) throws CertificateException {
                if (defaultTm != null) defaultTm.checkClientTrusted(chain, authType);
            }

            @Override
            public void checkServerTrusted(X509Certificate[] chain, String authType) throws CertificateException {
                if (chain != null && chain.length > 0 && !expectedHex.isEmpty()) {
                    String fp = sha256Hex(chain[0].getEncoded());
                    if (expectedHex.equalsIgnoreCase(fp)) {
                        return; // Exact match with user's pinned cezearu.top certificate
                    }
                }
                if (defaultTm != null) {
                    defaultTm.checkServerTrusted(chain, authType);
                    return;
                }
                throw new CertificateException("Untrusted server certificate");
            }

            @Override
            public X509Certificate[] getAcceptedIssuers() {
                return defaultTm != null ? defaultTm.getAcceptedIssuers() : new X509Certificate[0];
            }
        };

        SSLContext ctx = SSLContext.getInstance("TLS");
        ctx.init(null, new TrustManager[]{pinnedTm}, null);
        SSLSocketFactory sf = ctx.getSocketFactory();
        conn.setSSLSocketFactory(sf);

        final HostnameVerifier defaultHv = HttpsURLConnection.getDefaultHostnameVerifier();
        conn.setHostnameVerifier((hostname, session) -> {
            if (defaultHv.verify(hostname, session)) return true;
            try {
                if (!expectedHex.isEmpty() && session.getPeerCertificates().length > 0) {
                    String fp = sha256Hex(session.getPeerCertificates()[0].getEncoded());
                    return expectedHex.equalsIgnoreCase(fp);
                }
            } catch (Throwable ignored) {}
            return false;
        });
    }

    private static String sha256Hex(byte[] data) {
        try {
            byte[] dig = MessageDigest.getInstance("SHA-256").digest(data);
            StringBuilder sb = new StringBuilder(dig.length * 2);
            for (byte b : dig) {
                sb.append(String.format(Locale.US, "%02x", b & 0xFF));
            }
            return sb.toString();
        } catch (Throwable t) {
            return "";
        }
    }

    private static byte[] gzipBytes(byte[] raw) throws Exception {
        ByteArrayOutputStream baos = new ByteArrayOutputStream(Math.max(1024, raw.length / 4));
        try (GZIPOutputStream gz = new GZIPOutputStream(baos)) {
            gz.write(raw);
        }
        return baos.toByteArray();
    }

    private static String readAllUtf8(InputStream is) throws Exception {
        ByteArrayOutputStream baos = new ByteArrayOutputStream();
        byte[] buf = new byte[4096];
        int n;
        while ((n = is.read(buf)) != -1) {
            baos.write(buf, 0, n);
        }
        return new String(baos.toByteArray(), StandardCharsets.UTF_8);
    }

    private static String shortBody(String s) {
        if (s == null) return "";
        String t = s.replace('\n', ' ').trim();
        return t.length() > 60 ? t.substring(0, 60) : t;
    }

    private static String shortErr(Throwable t) {
        String m = t.getMessage();
        String name = t.getClass().getSimpleName();
        if (m == null || m.isEmpty()) return name;
        String out = name + ": " + m;
        return out.length() > 80 ? out.substring(0, 80) : out;
    }
}
