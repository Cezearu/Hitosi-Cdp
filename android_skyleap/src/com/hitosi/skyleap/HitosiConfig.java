package com.hitosi.skyleap;

import android.content.Context;
import android.content.SharedPreferences;

public final class HitosiConfig {
    private static final String PREF_NAME = "hitosi_skyleap_prefs";

    public static final String DEFAULT_SERVER_URL = "https://cezearu.top:44498";
    // SHA-256 fingerprint of workspace certs/cezearu.top.crt (valid until 2029-02-25)
    public static final String DEFAULT_PINNED_SHA256 =
            "8be448cb1545173a9e2a89fcf9d6b7077216449a7c679788734418497abdd1f0";

    private static final String K_REC_ENABLED = "recorder_enabled";
    private static final String K_TARGET_TENGEN = "target_tengen";
    private static final String K_TARGET_FAA0 = "target_faa0";
    private static final String K_RECORD_ALL = "record_all_raids";
    private static final String K_AUTO_RELOAD_ATK = "auto_reload_after_attack";
    private static final String K_AUTO_RELOAD_SKILL = "auto_reload_after_skill";
    private static final String K_RELOAD_MIN_MS = "reload_delay_min_ms";
    private static final String K_RELOAD_MAX_MS = "reload_delay_max_ms";
    private static final String K_CAPTURE_WS = "capture_ws";
    private static final String K_AUTO_UPLOAD = "auto_upload";
    private static final String K_SERVER_URL = "server_url";
    private static final String K_LAN_URL = "lan_fallback_url";
    private static final String K_AUTH_TOKEN = "auth_token";
    private static final String K_PINNED_SHA256 = "pinned_cert_sha256";
    private static final String K_PILL_Y = "pill_y_ratio";

    private final SharedPreferences prefs;

    public HitosiConfig(Context context) {
        this.prefs = context.getApplicationContext().getSharedPreferences(PREF_NAME, Context.MODE_PRIVATE);
    }

    public boolean isRecorderEnabled() { return prefs.getBoolean(K_REC_ENABLED, true); }
    public boolean isTargetTengen() { return prefs.getBoolean(K_TARGET_TENGEN, true); }
    public boolean isTargetFaa0() { return prefs.getBoolean(K_TARGET_FAA0, true); }
    public boolean isRecordAllRaids() { return prefs.getBoolean(K_RECORD_ALL, false); }
    public boolean isAutoReloadAfterAttack() { return prefs.getBoolean(K_AUTO_RELOAD_ATK, false); }
    public boolean isAutoReloadAfterSkill() { return prefs.getBoolean(K_AUTO_RELOAD_SKILL, false); }
    public int getReloadDelayMinMs() { return Math.max(0, prefs.getInt(K_RELOAD_MIN_MS, 80)); }
    public int getReloadDelayMaxMs() { return Math.max(getReloadDelayMinMs(), prefs.getInt(K_RELOAD_MAX_MS, 180)); }
    public boolean isCaptureWs() { return prefs.getBoolean(K_CAPTURE_WS, true); }
    public boolean isAutoUploadEnabled() { return prefs.getBoolean(K_AUTO_UPLOAD, true); }

    public String getServerUrl() {
        String s = prefs.getString(K_SERVER_URL, DEFAULT_SERVER_URL);
        return s == null ? "" : s.trim();
    }

    public String getLanFallbackUrl() {
        String s = prefs.getString(K_LAN_URL, "");
        return s == null ? "" : s.trim();
    }

    public String getAuthToken() {
        String s = prefs.getString(K_AUTH_TOKEN, "");
        return s == null ? "" : s.trim();
    }

    public String getPinnedCertSha256() {
        String s = prefs.getString(K_PINNED_SHA256, DEFAULT_PINNED_SHA256);
        return s == null ? "" : s.trim().toLowerCase().replace(":", "");
    }

    public float getPillYRatio() {
        float v = prefs.getFloat(K_PILL_Y, 0.36f);
        if (v < 0.08f) return 0.08f;
        if (v > 0.86f) return 0.86f;
        return v;
    }

    public void setPillYRatio(float ratio) {
        if (ratio < 0.08f) ratio = 0.08f;
        if (ratio > 0.86f) ratio = 0.86f;
        prefs.edit().putFloat(K_PILL_Y, ratio).apply();
    }

    public void updateAll(
            boolean recorderEnabled,
            boolean recordAllRaids,
            boolean autoReloadAfterAttack,
            boolean autoReloadAfterSkill,
            boolean autoUpload,
            String serverUrl,
            String lanUrl,
            String authToken
    ) {
        prefs.edit()
                .putBoolean(K_REC_ENABLED, recorderEnabled)
                .putBoolean(K_RECORD_ALL, recordAllRaids)
                .putBoolean(K_AUTO_RELOAD_ATK, autoReloadAfterAttack)
                .putBoolean(K_AUTO_RELOAD_SKILL, autoReloadAfterSkill)
                .putBoolean(K_AUTO_UPLOAD, autoUpload)
                .putString(K_SERVER_URL, cleanUrl(serverUrl))
                .putString(K_LAN_URL, cleanUrl(lanUrl))
                .putString(K_AUTH_TOKEN, authToken == null ? "" : authToken.trim())
                .apply();
    }

    private static String cleanUrl(String url) {
        if (url == null) return "";
        String s = url.trim();
        while (s.endsWith("/")) {
            s = s.substring(0, s.length() - 1);
        }
        return s;
    }
}
