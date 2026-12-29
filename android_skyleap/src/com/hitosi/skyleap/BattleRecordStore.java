package com.hitosi.skyleap;

import android.content.Context;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.Date;
import java.util.LinkedHashMap;
import java.util.LinkedList;
import java.util.List;
import java.util.Locale;
import java.util.TimeZone;

/**
 * Offline GBF high-difficulty raid recorder producing 100% HitosiCDP-compatible
 * {@code raw_packets.jsonl} + {@code meta.json} + rolling DeckCache API ring buffer.
 */
public final class BattleRecordStore {
    public interface Callbacks {
        void onStateUpdated();
        void onScheduleAutoReload(String raidId, String kind, int delayMs);
        void onRecordReadyForUpload(String raidId);
    }

    public static final class SessionState {
        public final String raidId;
        public final String questId;
        public final String raidKind;
        public final String bossName;
        public final File recordDir;
        public final String startedAt;
        public int packetCount;
        public int turn = 1;
        public boolean finished;
        public String result = "in_progress";

        SessionState(String raidId, String questId, String raidKind, String bossName, File dir, String startedAt) {
            this.raidId = raidId;
            this.questId = questId;
            this.raidKind = raidKind;
            this.bossName = bossName;
            this.recordDir = dir;
            this.startedAt = startedAt;
        }

        public String autoReloadTag(HitosiConfig cfg) {
            if (cfg == null) return "";
            if (cfg.isAutoReloadAfterAttack() || cfg.isAutoReloadAfterSkill()) return "↻";
            return "";
        }
    }

    private static final int MAX_DECK_API_CACHE = 16;
    private static final int MAX_SYNCED_ARCHIVE_KEEP = 40;
    private static final long RELOAD_DEBOUNCE_MS = 400L;

    private static final String[] DECK_API_PATHS = new String[]{
            "/party/deck",
            "/party/job_equipped",
            "/party/npc/",
            "/npc/npc/",
            "/quest/content/supporter",
            "/quest/create_quest",
            "/quest/raid_deck_data_create"
    };

    private static final String[] WS_INTERESTING = new String[]{
            "bossUpdate", "memberJoin", "uniqueGaugeUp", "battleFinish"
    };

    private final File rootDir;
    private final HitosiConfig config;
    private final Callbacks callbacks;
    private final Object lock = new Object();

    private final LinkedHashMap<String, SessionState> sessions = new LinkedHashMap<>();
    private final LinkedList<JSONObject> recentDeckApis = new LinkedList<>();
    private volatile String currentRaidId = "";
    private volatile String currentHash = "";
    private long lastReloadAtMs = 0L;

    public BattleRecordStore(Context context, HitosiConfig config, Callbacks callbacks) {
        this.rootDir = new File(context.getApplicationContext().getFilesDir(), "hitosi_records");
        if (!rootDir.exists()) {
            //noinspection ResultOfMethodCallIgnored
            rootDir.mkdirs();
        }
        this.config = config;
        this.callbacks = callbacks;
    }

    public File getRootDir() { return rootDir; }

    public SessionState getActiveSessionSnapshot() {
        synchronized (lock) {
            SessionState s = currentRaidId.isEmpty() ? null : sessions.get(currentRaidId);
            if (s == null || s.finished) return null;
            return s;
        }
    }

    public int countPendingUploads() {
        int count = 0;
        File[] dirs = rootDir.listFiles();
        if (dirs == null) return 0;
        for (File d : dirs) {
            if (!d.isDirectory()) continue;
            File raw = new File(d, "raw_packets.jsonl");
            if (!raw.isFile() || raw.length() == 0) continue;
            JSONObject meta = readJsonObject(new File(d, "meta.json"));
            if (meta == null || !meta.optBoolean("synced", false)) {
                count++;
            }
        }
        return count;
    }

    public List<File> listPendingRecordDirs() {
        List<File> out = new ArrayList<>();
        File[] dirs = rootDir.listFiles();
        if (dirs == null) return out;
        Arrays.sort(dirs, (a, b) -> Long.compare(a.lastModified(), b.lastModified()));
        for (File d : dirs) {
            if (!d.isDirectory()) continue;
            File raw = new File(d, "raw_packets.jsonl");
            if (!raw.isFile() || raw.length() == 0) continue;
            JSONObject meta = readJsonObject(new File(d, "meta.json"));
            if (meta == null || !meta.optBoolean("synced", false)) {
                out.add(d);
            }
        }
        return out;
    }

    public File getRecordDirByRaidId(String raidId) {
        if (raidId == null || raidId.trim().isEmpty()) return null;
        return new File(rootDir, sanitizeRaidId(raidId));
    }

    public void markSynced(File dir, boolean ok, String error) {
        if (dir == null || !dir.isDirectory()) return;
        synchronized (lock) {
            File metaFile = new File(dir, "meta.json");
            JSONObject meta = readJsonObject(metaFile);
            if (meta == null) meta = new JSONObject();
            try {
                meta.put("synced", ok);
                meta.put("sync_error", error == null ? "" : error);
                meta.put("synced_at", ok ? nowIsoBj() : meta.optString("synced_at", ""));
                writeTextAtomic(metaFile, meta.toString(2));
            } catch (Throwable ignored) {}
        }
        if (ok) {
            pruneOldSyncedArchives();
        }
        callbacks.onStateUpdated();
    }

    public void onUrlChanged(String newUrl, String newHash) {
        currentHash = newHash == null ? "" : newHash;
        String finalizeRaidId = null;
        synchronized (lock) {
            SessionState sess = currentRaidId.isEmpty() ? null : sessions.get(currentRaidId);
            if (sess == null || sess.finished || sess.packetCount <= 0) return;

            boolean inSameRaid = currentHash.contains("#raid")
                    && !currentHash.contains("#result")
                    && (sess.raidId.isEmpty() || currentHash.contains("/" + sess.raidId));
            if (inSameRaid) return;

            if (currentHash.contains("#result")) {
                sess.finished = true;
                updateMeta(sess.recordDir, "finished", true, null, null);
                finalizeRaidId = sess.raidId;
            } else if (!currentHash.isEmpty()) {
                sess.finished = true;
                sess.result = "retreat";
                updateMeta(sess.recordDir, "finished", true, "forced_result", "retreat");
                finalizeRaidId = sess.raidId;
            }
        }
        if (finalizeRaidId != null) {
            callbacks.onStateUpdated();
            if (config.isAutoUploadEnabled()) {
                callbacks.onRecordReadyForUpload(finalizeRaidId);
            }
        }
    }

    public String finalizeCurrentManually() {
        String rid = null;
        synchronized (lock) {
            SessionState sess = currentRaidId.isEmpty() ? null : sessions.get(currentRaidId);
            if (sess != null && sess.packetCount > 0) {
                sess.finished = true;
                if ("in_progress".equals(sess.result)) {
                    sess.result = "retreat";
                    updateMeta(sess.recordDir, "finished", true, "forced_result", "retreat");
                } else {
                    updateMeta(sess.recordDir, "finished", true, null, null);
                }
                rid = sess.raidId;
            }
        }
        if (rid != null) {
            callbacks.onStateUpdated();
            callbacks.onRecordReadyForUpload(rid);
        }
        return rid;
    }

    public void onApiJson(String url, String path, String requestBody, JSONObject responseJson) {
        if (path == null || responseJson == null) return;
        String lowPath = path.toLowerCase(Locale.US);

        // 1. Always passively cache Deck / Party / Supporter APIs (zero overhead)
        if (isDeckApiPath(lowPath)) {
            cacheDeckApi(path, requestBody, responseJson);
        }

        if (!config.isRecorderEnabled()) return;
        if (!lowPath.contains("/rest/raid/") && !lowPath.contains("/rest/multiraid/")) return;

        String kind = classifyRestPacket(lowPath);
        if (kind.isEmpty()) return;

        JSONObject reqObj = parseJsonObjectOrEmpty(requestBody);

        if ("start".equals(kind)) {
            String raidId = extractStringField(responseJson, "raid_id");
            if (raidId.isEmpty()) return;
            String questId = extractStringField(responseJson, "quest_id");
            String bossName = extractBossName(responseJson);
            String raidKind = matchTargetRaid(questId, bossName);
            if (raidKind.isEmpty()) return;

            SessionState sess = openOrResumeSession(raidId, questId, raidKind, bossName, responseJson);
            int turn = responseJson.optInt("turn", sess.turn);
            synchronized (lock) {
                sess.turn = turn > 0 ? turn : sess.turn;
            }
            appendPacket(sess, buildPacketJson(raidId, "start", path, reqObj, responseJson));
            callbacks.onStateUpdated();
            return;
        }

        String raidId = extractStringField(reqObj, "raid_id");
        if (raidId.isEmpty()) raidId = extractStringField(responseJson, "raid_id");
        if (raidId.isEmpty()) raidId = currentRaidId;
        if (raidId.isEmpty()) return;

        SessionState sess;
        synchronized (lock) {
            sess = sessions.get(raidId);
        }
        if (sess == null || sess.finished) return;

        // Update turn counter
        JSONObject statusObj = responseJson.optJSONObject("status");
        if (statusObj != null && statusObj.has("turn")) {
            int t = statusObj.optInt("turn", sess.turn);
            if (t > 0) {
                synchronized (lock) { sess.turn = t; }
            }
        }

        // Write & flush packet to disk BEFORE any auto-reload!
        appendPacket(sess, buildPacketJson(raidId, kind, path, reqObj, responseJson));

        // Inspect scenario for win / lose / captcha
        boolean[] flags = inspectScenarioOutcome(responseJson);
        boolean hasWin = flags[0];
        boolean hasLose = flags[1];
        boolean hasCaptcha = flags[2];

        if (hasWin || hasLose) {
            synchronized (lock) {
                sess.finished = true;
                sess.result = hasWin ? "win" : "lose";
                updateMeta(sess.recordDir, "finished", true, "result", sess.result);
            }
            callbacks.onStateUpdated();
            if (config.isAutoUploadEnabled()) {
                callbacks.onRecordReadyForUpload(raidId);
            }
            return;
        }

        callbacks.onStateUpdated();

        // Optional safe auto-reload after packet flushed to disk
        if (!hasCaptcha) {
            boolean wantReload = ("attack".equals(kind) && config.isAutoReloadAfterAttack())
                    || (("ability".equals(kind) || "summon".equals(kind) || "fc".equals(kind))
                    && config.isAutoReloadAfterSkill());
            if (wantReload && isSafeBattleHash(raidId)) {
                long now = System.currentTimeMillis();
                boolean allowed = false;
                synchronized (lock) {
                    if (now - lastReloadAtMs >= RELOAD_DEBOUNCE_MS) {
                        lastReloadAtMs = now;
                        allowed = true;
                    }
                }
                if (allowed) {
                    int minMs = config.getReloadDelayMinMs();
                    int maxMs = config.getReloadDelayMaxMs();
                    int delay = minMs + (maxMs > minMs ? (int) (Math.random() * (maxMs - minMs + 1)) : 0);
                    callbacks.onScheduleAutoReload(raidId, kind, delay);
                }
            }
        }
    }

    public void onWsFrame(String payload) {
        if (!config.isRecorderEnabled() || !config.isCaptureWs() || payload == null || payload.isEmpty()) return;
        SessionState sess;
        synchronized (lock) {
            sess = currentRaidId.isEmpty() ? null : sessions.get(currentRaidId);
        }
        if (sess == null || sess.finished) return;

        JSONObject wsEv = extractWsEvent(payload);
        if (wsEv == null) return;
        try {
            JSONObject rec = new JSONObject();
            rec.put("ts", nowIsoBj());
            rec.put("raid_id", sess.raidId);
            rec.put("kind", "ws");
            rec.put("path", "ws");
            rec.put("ws_event", wsEv);
            appendPacket(sess, rec);
        } catch (Throwable ignored) {}
    }

    private SessionState openOrResumeSession(
            String raidId, String questId, String raidKind, String bossName, JSONObject startRes
    ) {
        String prevToUpload = null;
        SessionState sess;
        synchronized (lock) {
            SessionState existing = sessions.get(raidId);
            if (existing != null) {
                if (existing.finished && "retreat".equals(existing.result)) {
                    existing.finished = false;
                    existing.result = "in_progress";
                    updateMeta(existing.recordDir, "finished", false, "forced_result", "");
                }
                currentRaidId = raidId;
                return existing;
            }

            if (!currentRaidId.isEmpty() && !currentRaidId.equals(raidId)) {
                SessionState old = sessions.get(currentRaidId);
                if (old != null && !old.finished && old.packetCount > 0) {
                    old.finished = true;
                    old.result = "retreat";
                    updateMeta(old.recordDir, "finished", true, "forced_result", "retreat");
                    prevToUpload = old.raidId;
                }
            }

            File dir = new File(rootDir, sanitizeRaidId(raidId));
            if (!dir.exists()) {
                //noinspection ResultOfMethodCallIgnored
                dir.mkdirs();
            }

            String startedAt = nowIsoBj();
            int existingCount = countLines(new File(dir, "raw_packets.jsonl"));
            sess = new SessionState(raidId, questId, raidKind, bossName, dir, startedAt);
            sess.packetCount = existingCount;
            sessions.put(raidId, sess);
            currentRaidId = raidId;

            // Write initial meta.json
            try {
                JSONObject meta = readJsonObject(new File(dir, "meta.json"));
                if (meta == null) meta = new JSONObject();
                meta.put("raid_id", raidId);
                meta.put("quest_id", questId);
                meta.put("raid_kind", raidKind);
                meta.put("boss_name", bossName);
                if (!meta.has("started_at") || meta.optString("started_at", "").isEmpty()) {
                    meta.put("started_at", startedAt);
                }
                meta.put("is_trial_multi", startRes.optBoolean("is_trial_multi", false));
                meta.put("source", "skyleap");
                meta.put("label", "SkyLeap");
                meta.put("synced", false);
                meta.put("finished", false);
                writeTextAtomic(new File(dir, "meta.json"), meta.toString(2));
            } catch (Throwable ignored) {}

            // Snapshot recent DeckCache APIs alongside this raid for PC fusion
            writeDeckApisSnapshot(new File(dir, "deck_apis.json"));

            // Keep map bounded
            while (sessions.size() > 10) {
                String oldest = sessions.keySet().iterator().next();
                if (oldest.equals(raidId)) break;
                sessions.remove(oldest);
            }
        }

        if (prevToUpload != null && config.isAutoUploadEnabled()) {
            callbacks.onRecordReadyForUpload(prevToUpload);
        }
        return sess;
    }

    private void appendPacket(SessionState sess, JSONObject record) {
        synchronized (lock) {
            try {
                sess.packetCount++;
                record.put("seq", sess.packetCount);
                File jsonl = new File(sess.recordDir, "raw_packets.jsonl");
                try (FileOutputStream fos = new FileOutputStream(jsonl, true);
                     OutputStreamWriter osw = new OutputStreamWriter(fos, StandardCharsets.UTF_8)) {
                    osw.write(record.toString());
                    osw.write('\n');
                    osw.flush();
                }
                // Mark unsynced whenever new packet lands
                updateMeta(sess.recordDir, "synced", false, "packet_count", String.valueOf(sess.packetCount));
            } catch (Throwable ignored) {}
        }
    }

    private void cacheDeckApi(String path, String requestBody, JSONObject responseJson) {
        synchronized (lock) {
            try {
                JSONObject item = new JSONObject();
                item.put("path", path);
                if (requestBody != null) item.put("request", requestBody);
                item.put("response", responseJson);
                recentDeckApis.addLast(item);
                while (recentDeckApis.size() > MAX_DECK_API_CACHE) {
                    recentDeckApis.removeFirst();
                }
            } catch (Throwable ignored) {}
        }
    }

    private void writeDeckApisSnapshot(File dest) {
        try {
            JSONArray arr = new JSONArray();
            for (JSONObject item : recentDeckApis) {
                arr.put(item);
            }
            if (arr.length() > 0) {
                writeTextAtomic(dest, arr.toString());
            }
        } catch (Throwable ignored) {}
    }

    private boolean isSafeBattleHash(String raidId) {
        String h = currentHash;
        if (h == null || h.isEmpty()) return true; // fallback if Page.navigatedWithinDocument hasn't fired yet
        if (!h.contains("#raid") || h.contains("#result")) return false;
        return raidId.isEmpty() || h.contains("/" + raidId);
    }

    private String matchTargetRaid(String questId, String bossName) {
        boolean isTengen = "305491".equals(questId)
                || bossName.contains("天元")
                || bossName.contains("六色")
                || bossName.contains("六竜の「");
        if (isTengen && (config.isTargetTengen() || config.isRecordAllRaids())) {
            return "tengen";
        }
        boolean isFaa0 = "305581".equals(questId)
                || bossName.contains("ダーク・ラプチャー・ゼロ")
                || (bossName.contains("ルシファー") && (bossName.contains("325") || bossName.contains("ゼロ")));
        if (isFaa0 && (config.isTargetFaa0() || config.isRecordAllRaids())) {
            return "faa0";
        }
        if (config.isRecordAllRaids()) {
            return "other";
        }
        return "";
    }

    private static boolean isDeckApiPath(String lowPath) {
        for (String p : DECK_API_PATHS) {
            if (lowPath.contains(p)) return true;
        }
        return false;
    }

    private static String classifyRestPacket(String p) {
        if (p.contains("/start.json")) return "start";
        if (p.contains("normal_attack_result")) return "attack";
        if (p.contains("ability_result") || p.contains("group_gauge_action_result")) return "ability";
        if (p.contains("summon_result")) return "summon";
        if (p.contains("fatal_chain_result")) return "fc";
        if (p.contains("event_temporary_item_result")) return "event_temporary";
        if (p.contains("temporary_item_result")) return "temporary";
        if (p.contains("user_recovery")) return "recovery";
        if (p.contains("guard_setting")) return "guard_setting";
        if (p.contains("special_skill_setting")) return "special_skill_setting";
        if (p.contains("get_select_if")) return "select_if";
        if (p.contains("get_hiddenweapon")) return "hiddenweapon";
        if (p.contains("assist") && (p.contains("multiraid") || p.contains("raid"))) return "assist";
        if (p.contains("retire")) return "retire";
        return "";
    }

    private static boolean[] inspectScenarioOutcome(JSONObject res) {
        boolean win = false, lose = false, captcha = false;
        try {
            if (res.has("popup_captcha") || res.has("auth_captcha") || res.optBoolean("is_captcha", false)) {
                captcha = true;
            }
            JSONArray sc = res.optJSONArray("scenario");
            if (sc != null) {
                for (int i = 0; i < sc.length(); i++) {
                    JSONObject step = sc.optJSONObject(i);
                    if (step == null) continue;
                    String cmd = step.optString("cmd", "");
                    if ("win".equals(cmd)) win = true;
                    else if ("lose".equals(cmd)) lose = true;
                }
            }
        } catch (Throwable ignored) {}
        return new boolean[]{win, lose, captcha};
    }

    private static JSONObject extractWsEvent(String payload) {
        boolean hit = false;
        for (String k : WS_INTERESTING) {
            if (payload.contains(k)) { hit = true; break; }
        }
        if (!hit) return null;
        int idx = payload.indexOf('[');
        if (idx < 0) return null;
        try {
            JSONArray arr = new JSONArray(payload.substring(idx));
            if (arr.length() < 2) return null;
            String evName = arr.optString(0, "");
            JSONObject body = arr.optJSONObject(1);
            if (body == null) return null;
            if (body.has("bossUpdate") && body.optJSONObject("bossUpdate") != null) {
                JSONObject p = body.optJSONObject("bossUpdate").optJSONObject("param");
                return new JSONObject().put("type", "bossUpdate").put("hp", p != null ? p.opt("boss1_hp") : null);
            }
            if ("bossUpdate".equals(evName)) {
                JSONObject p = body.optJSONObject("param") != null ? body.optJSONObject("param") : body;
                return new JSONObject().put("type", "bossUpdate").put("hp", p.opt("boss1_hp"));
            }
            if (body.has("memberJoin") && body.optJSONObject("memberJoin") != null) {
                JSONObject m = body.optJSONObject("memberJoin").optJSONObject("member");
                return new JSONObject().put("type", "memberJoin")
                        .put("nickname", m != null ? m.optString("nickname", "") : "")
                        .put("user_id", m != null ? m.optString("user_id", "") : "");
            }
            if ("memberJoin".equals(evName)) {
                JSONObject m = body.optJSONObject("member") != null ? body.optJSONObject("member") : body;
                return new JSONObject().put("type", "memberJoin")
                        .put("nickname", m.optString("nickname", ""))
                        .put("user_id", m.optString("user_id", ""));
            }
            if (body.has("uniqueGaugeUp") || "uniqueGaugeUp".equals(evName)) {
                JSONObject ug = body.optJSONObject("uniqueGaugeUp") != null ? body.optJSONObject("uniqueGaugeUp") : body;
                JSONObject p = ug.optJSONObject("param") != null ? ug.optJSONObject("param") : ug;
                return new JSONObject().put("type", "uniqueGaugeUp").put("after_gauge", p.opt("after_gauge"));
            }
            if (body.has("battleFinish") || "battleFinish".equals(evName)) {
                return new JSONObject().put("type", "battleFinish");
            }
        } catch (Throwable ignored) {}
        return null;
    }

    private static JSONObject buildPacketJson(String raidId, String kind, String path, JSONObject req, JSONObject res) {
        JSONObject rec = new JSONObject();
        try {
            rec.put("ts", nowIsoBj());
            rec.put("raid_id", raidId);
            rec.put("kind", kind);
            rec.put("path", path);
            rec.put("request", req);
            rec.put("response", res);
        } catch (Throwable ignored) {}
        return rec;
    }

    private static String extractBossName(JSONObject startRes) {
        try {
            JSONObject boss = startRes.optJSONObject("boss");
            if (boss != null) {
                JSONArray params = boss.optJSONArray("param");
                if (params != null && params.length() > 0) {
                    JSONObject b0 = params.optJSONObject(0);
                    if (b0 != null) {
                        String m = b0.optString("monster", "");
                        if (!m.isEmpty()) return m;
                        JSONObject nm = b0.optJSONObject("name");
                        if (nm != null) return nm.optString("ja", "");
                    }
                }
            }
        } catch (Throwable ignored) {}
        return "";
    }

    private static String extractStringField(JSONObject obj, String key) {
        if (obj == null || !obj.has(key) || obj.isNull(key)) return "";
        Object v = obj.opt(key);
        return v == null ? "" : String.valueOf(v).trim();
    }

    private static JSONObject parseJsonObjectOrEmpty(String raw) {
        if (raw == null || raw.trim().isEmpty()) return new JSONObject();
        try {
            return new JSONObject(raw);
        } catch (Throwable t) {
            return new JSONObject();
        }
    }

    private void updateMeta(File dir, String boolKey, boolean boolVal, String strKey, String strVal) {
        try {
            File metaFile = new File(dir, "meta.json");
            JSONObject meta = readJsonObject(metaFile);
            if (meta == null) meta = new JSONObject();
            if (boolKey != null) meta.put(boolKey, boolVal);
            if (strKey != null) meta.put(strKey, strVal == null ? "" : strVal);
            writeTextAtomic(metaFile, meta.toString(2));
        } catch (Throwable ignored) {}
    }

    private void pruneOldSyncedArchives() {
        try {
            File[] dirs = rootDir.listFiles();
            if (dirs == null) return;
            List<File> synced = new ArrayList<>();
            for (File d : dirs) {
                if (!d.isDirectory()) continue;
                JSONObject meta = readJsonObject(new File(d, "meta.json"));
                if (meta != null && meta.optBoolean("synced", false)) {
                    synced.add(d);
                }
            }
            if (synced.size() <= MAX_SYNCED_ARCHIVE_KEEP) return;
            Collections.sort(synced, (a, b) -> Long.compare(a.lastModified(), b.lastModified()));
            int toDelete = synced.size() - MAX_SYNCED_ARCHIVE_KEEP;
            for (int i = 0; i < toDelete; i++) {
                deleteRecursive(synced.get(i));
            }
        } catch (Throwable ignored) {}
    }

    private static void deleteRecursive(File f) {
        if (f.isDirectory()) {
            File[] kids = f.listFiles();
            if (kids != null) {
                for (File k : kids) deleteRecursive(k);
            }
        }
        //noinspection ResultOfMethodCallIgnored
        f.delete();
    }

    private static int countLines(File f) {
        if (!f.isFile()) return 0;
        int n = 0;
        try (BufferedReader br = new BufferedReader(new InputStreamReader(new FileInputStream(f), StandardCharsets.UTF_8))) {
            while (br.readLine() != null) n++;
        } catch (Throwable ignored) {}
        return n;
    }

    public static JSONObject readJsonObject(File f) {
        if (f == null || !f.isFile()) return null;
        try {
            return new JSONObject(readFileText(f));
        } catch (Throwable t) {
            return null;
        }
    }

    public static String readFileText(File f) throws Exception {
        StringBuilder sb = new StringBuilder();
        try (BufferedReader br = new BufferedReader(new InputStreamReader(new FileInputStream(f), StandardCharsets.UTF_8))) {
            char[] buf = new char[8192];
            int n;
            while ((n = br.read(buf)) != -1) {
                sb.append(buf, 0, n);
            }
        }
        return sb.toString();
    }

    private static void writeTextAtomic(File dest, String text) throws Exception {
        File tmp = new File(dest.getParentFile(), dest.getName() + ".tmp");
        try (FileOutputStream fos = new FileOutputStream(tmp, false);
             OutputStreamWriter osw = new OutputStreamWriter(fos, StandardCharsets.UTF_8)) {
            osw.write(text);
            osw.flush();
        }
        if (!tmp.renameTo(dest)) {
            // Fallback copy if rename fails
            try (FileOutputStream fos = new FileOutputStream(dest, false);
                 OutputStreamWriter osw = new OutputStreamWriter(fos, StandardCharsets.UTF_8)) {
                osw.write(text);
                osw.flush();
            }
            //noinspection ResultOfMethodCallIgnored
            tmp.delete();
        }
    }

    private static String sanitizeRaidId(String raidId) {
        return raidId.replaceAll("[^0-9A-Za-z_-]", "_");
    }

    public static String nowIsoBj() {
        SimpleDateFormat sdf = new SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss+08:00", Locale.US);
        sdf.setTimeZone(TimeZone.getTimeZone("GMT+8"));
        return sdf.format(new Date());
    }
}
