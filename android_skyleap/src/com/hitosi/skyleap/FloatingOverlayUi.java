package com.hitosi.skyleap;

import android.app.Activity;
import android.app.AlertDialog;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.Switch;
import android.widget.TextView;
import android.widget.Toast;

import java.lang.ref.WeakReference;

/**
 * Minimal draggable in-Activity floating pill + settings/sync dialog.
 * Requires zero SYSTEM_ALERT_WINDOW permission.
 */
public final class FloatingOverlayUi {
    private static final String PILL_TAG = "hitosi_skyleap_floating_pill";

    private final HitosiConfig config;
    private final LocalCdpClient cdp;
    private final BattleRecordStore store;
    private final SyncUploader uploader;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());

    private WeakReference<Activity> currentActivityRef = new WeakReference<>(null);
    private WeakReference<TextView> pillViewRef = new WeakReference<>(null);

    public FloatingOverlayUi(
            HitosiConfig config,
            LocalCdpClient cdp,
            BattleRecordStore store,
            SyncUploader uploader
    ) {
        this.config = config;
        this.cdp = cdp;
        this.store = store;
        this.uploader = uploader;
    }

    public void attachToActivity(Activity activity) {
        if (activity == null || activity.isFinishing()) return;
        // Skip transparent / dialog helper activities
        String cls = activity.getClass().getName();
        if (cls.contains("Dialog") || cls.contains("Permission") || cls.contains("Proxy")) return;

        currentActivityRef = new WeakReference<>(activity);
        mainHandler.post(() -> {
            try {
                View content = activity.findViewById(android.R.id.content);
                if (!(content instanceof FrameLayout)) return;
                FrameLayout root = (FrameLayout) content;

                View existing = root.findViewWithTag(PILL_TAG);
                if (existing instanceof TextView) {
                    pillViewRef = new WeakReference<>((TextView) existing);
                    refreshPillLocked((TextView) existing);
                    return;
                }

                TextView pill = buildPillView(activity, root);
                FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT
                );
                lp.gravity = Gravity.END | Gravity.TOP;
                lp.rightMargin = dp(activity, 6);
                int screenH = activity.getResources().getDisplayMetrics().heightPixels;
                lp.topMargin = Math.max(dp(activity, 48), (int) (screenH * config.getPillYRatio()));

                root.addView(pill, lp);
                pillViewRef = new WeakReference<>(pill);
                refreshPillLocked(pill);
            } catch (Throwable ignored) {}
        });
    }

    public void refreshPill() {
        mainHandler.post(() -> {
            TextView pill = pillViewRef.get();
            if (pill != null) {
                refreshPillLocked(pill);
            }
        });
    }

    private TextView buildPillView(Activity activity, FrameLayout root) {
        TextView tv = new TextView(activity);
        tv.setTag(PILL_TAG);
        tv.setTextColor(Color.WHITE);
        tv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f);
        tv.setTypeface(Typeface.MONOSPACE, Typeface.BOLD);
        tv.setPadding(dp(activity, 8), dp(activity, 5), dp(activity, 8), dp(activity, 5));
        tv.setElevation(dp(activity, 6));
        tv.setClickable(true);
        tv.setBackground(makePillBg(0xCC181B22, 0xFF475569, dp(activity, 14)));

        final float[] downRaw = new float[2];
        final int[] startTop = new int[1];
        final boolean[] moved = new boolean[1];
        final int slop = dp(activity, 6);

        tv.setOnTouchListener((v, ev) -> {
            FrameLayout.LayoutParams lp = (FrameLayout.LayoutParams) v.getLayoutParams();
            int action = ev.getActionMasked();
            if (action == MotionEvent.ACTION_DOWN) {
                downRaw[0] = ev.getRawX();
                downRaw[1] = ev.getRawY();
                startTop[0] = lp.topMargin;
                moved[0] = false;
                return true;
            } else if (action == MotionEvent.ACTION_MOVE) {
                float dy = ev.getRawY() - downRaw[1];
                float dx = ev.getRawX() - downRaw[0];
                if (Math.abs(dy) > slop || Math.abs(dx) > slop) {
                    moved[0] = true;
                }
                if (moved[0]) {
                    int maxTop = Math.max(dp(activity, 64), root.getHeight() - v.getHeight() - dp(activity, 48));
                    int nextTop = Math.max(dp(activity, 36), Math.min(maxTop, startTop[0] + (int) dy));
                    lp.topMargin = nextTop;
                    v.setLayoutParams(lp);
                }
                return true;
            } else if (action == MotionEvent.ACTION_UP) {
                if (moved[0]) {
                    int rh = Math.max(1, root.getHeight());
                    config.setPillYRatio((float) lp.topMargin / rh);
                } else {
                    openSettingsDialog(activity);
                }
                return true;
            }
            return false;
        });
        return tv;
    }

    private void refreshPillLocked(TextView pill) {
        try {
            BattleRecordStore.SessionState sess = store.getActiveSessionSnapshot();
            int pending = store.countPendingUploads();
            boolean up = uploader.isUploading();
            boolean recOn = config.isRecorderEnabled();

            int radius = dp(pill.getContext(), 14);
            if (up) {
                pill.setText("↑ 同步");
                pill.setBackground(makePillBg(0xDD1E3A8A, 0xFF60A5FA, radius));
            } else if (sess != null) {
                String tag = sess.autoReloadTag(config);
                pill.setText("● T" + sess.turn + tag);
                pill.setBackground(makePillBg(0xDD7F1D1D, 0xFFF87171, radius));
            } else if (!recOn) {
                pill.setText("H 关");
                pill.setBackground(makePillBg(0xAA1F2937, 0xFF6B7280, radius));
            } else if (pending > 0) {
                pill.setText("H·" + pending);
                pill.setBackground(makePillBg(0xCC78350F, 0xFFFBBF24, radius));
            } else {
                pill.setText("H");
                pill.setBackground(makePillBg(0xAA111827, 0xFF38BDF8, radius));
            }
        } catch (Throwable ignored) {}
    }

    private void openSettingsDialog(Activity activity) {
        try {
            ScrollView scroll = new ScrollView(activity);
            LinearLayout root = new LinearLayout(activity);
            root.setOrientation(LinearLayout.VERTICAL);
            root.setBackgroundColor(0xFF141821);
            int pad = dp(activity, 16);
            root.setPadding(pad, dp(activity, 12), pad, dp(activity, 12));
            scroll.addView(root);

            // Live status banner
            BattleRecordStore.SessionState sess = store.getActiveSessionSnapshot();
            int pending = store.countPendingUploads();
            StringBuilder st = new StringBuilder();
            st.append("CDP: ").append(cdp.getStatusText());
            if (sess != null) {
                st.append("\n录制中: ").append(sess.bossName.isEmpty() ? sess.raidKind : sess.bossName)
                        .append(" · T").append(sess.turn).append(" · ").append(sess.packetCount).append("包");
            }
            st.append("\n待同步: ").append(pending).append(" 场  |  最近: ").append(uploader.getLastSyncSummary());

            TextView statusView = new TextView(activity);
            statusView.setText(st.toString());
            statusView.setTextColor(0xFFCBD5E1);
            statusView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f);
            statusView.setPadding(dp(activity, 10), dp(activity, 8), dp(activity, 10), dp(activity, 8));
            statusView.setBackground(makePillBg(0xFF1E293B, 0xFF334155, dp(activity, 8)));
            root.addView(statusView);

            // Switches
            Switch swEnabled = addSwitch(activity, root, "高难录包开关", config.isRecorderEnabled());
            Switch swAll = addSwitch(activity, root, "录制全部副本（关闭=仅天元/极法）", config.isRecordAllRaids());
            Switch swReloadAtk = addSwitch(activity, root, "攻击收包后自动刷新", config.isAutoReloadAfterAttack());
            Switch swReloadSkill = addSwitch(activity, root, "技能/召唤收包后自动刷新", config.isAutoReloadAfterSkill());
            Switch swAutoUpload = addSwitch(activity, root, "战后自动上传 PC", config.isAutoUploadEnabled());

            // Server config fields
            EditText etServer = addInput(activity, root, "公网服务器地址", config.getServerUrl(),
                    "https://cezearu.top:44498", false);
            EditText etLan = addInput(activity, root, "局域网备用地址（可选）", config.getLanFallbackUrl(),
                    "https://192.168.1.x:8098", false);
            EditText etToken = addInput(activity, root, "鉴权密钥（Token 或 账号:密码）", config.getAuthToken(),
                    "与 PC 端一致", true);

            // Action row
            LinearLayout actions = new LinearLayout(activity);
            actions.setOrientation(LinearLayout.HORIZONTAL);
            LinearLayout.LayoutParams alp = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            alp.topMargin = dp(activity, 12);
            root.addView(actions, alp);

            Runnable saveInputs = () -> {
                config.updateAll(
                        swEnabled.isChecked(),
                        swAll.isChecked(),
                        swReloadAtk.isChecked(),
                        swReloadSkill.isChecked(),
                        swAutoUpload.isChecked(),
                        etServer.getText().toString(),
                        etLan.getText().toString(),
                        etToken.getText().toString()
                );
                refreshPill();
            };

            Button btnPing = makeActionBtn(activity, "测试连接", 0xFF1E3A8A);
            btnPing.setOnClickListener(v -> {
                saveInputs.run();
                statusView.setText("正在测试连接...");
                uploader.pingAsync((ok, msg) -> mainHandler.post(() -> {
                    statusView.setText((ok ? "✓ " : "✗ ") + msg);
                    Toast.makeText(activity, msg, Toast.LENGTH_SHORT).show();
                }));
            });

            Button btnSync = makeActionBtn(activity, "立即同步(" + pending + ")", 0xFF065F46);
            btnSync.setOnClickListener(v -> {
                saveInputs.run();
                statusView.setText("正在上传待同步录像...");
                uploader.uploadAllPendingAsync((ok, msg) -> mainHandler.post(() -> {
                    statusView.setText((ok ? "✓ " : "✗ ") + msg);
                    refreshPill();
                    Toast.makeText(activity, msg, Toast.LENGTH_SHORT).show();
                }));
            });

            actions.addView(btnPing, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
            View spacer = new View(activity);
            actions.addView(spacer, new LinearLayout.LayoutParams(dp(activity, 8), 1));
            actions.addView(btnSync, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

            AlertDialog.Builder b = new AlertDialog.Builder(activity, android.R.style.Theme_DeviceDefault_Dialog_Alert);
            b.setTitle("Hitosi SkyLeap");
            b.setView(scroll);
            b.setPositiveButton("保存", (d, w) -> {
                saveInputs.run();
                Toast.makeText(activity, "设置已保存", Toast.LENGTH_SHORT).show();
            });
            if (sess != null) {
                b.setNeutralButton("结束并上传本场", (d, w) -> {
                    saveInputs.run();
                    String rid = store.finalizeCurrentManually();
                    if (rid != null) {
                        Toast.makeText(activity, "已封口并开始上传: " + rid, Toast.LENGTH_SHORT).show();
                    }
                });
            }
            b.setNegativeButton("关闭", null);
            b.show();
        } catch (Throwable t) {
            Toast.makeText(activity, "打开面板失败: " + t.getMessage(), Toast.LENGTH_SHORT).show();
        }
    }

    private static Switch addSwitch(Activity act, LinearLayout parent, String label, boolean checked) {
        Switch sw = new Switch(act);
        sw.setText(label);
        sw.setTextColor(0xFFF1F5F9);
        sw.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f);
        sw.setChecked(checked);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.topMargin = dp(act, 8);
        parent.addView(sw, lp);
        return sw;
    }

    private static EditText addInput(
            Activity act, LinearLayout parent, String label, String value, String hint, boolean secret
    ) {
        TextView tv = new TextView(act);
        tv.setText(label);
        tv.setTextColor(0xFF94A3B8);
        tv.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f);
        LinearLayout.LayoutParams tlp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        tlp.topMargin = dp(act, 10);
        parent.addView(tv, tlp);

        EditText et = new EditText(act);
        et.setText(value);
        et.setHint(hint);
        et.setTextColor(0xFFF8FAFC);
        et.setHintTextColor(0xFF64748B);
        et.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f);
        et.setSingleLine(true);
        if (secret) {
            et.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        } else {
            et.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        }
        parent.addView(et, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        return et;
    }

    private static Button makeActionBtn(Activity act, String text, int bgColor) {
        Button btn = new Button(act);
        btn.setText(text);
        btn.setTextColor(Color.WHITE);
        btn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
        btn.setAllCaps(false);
        btn.setBackground(makePillBg(bgColor, 0x44FFFFFF, dp(act, 8)));
        return btn;
    }

    private static GradientDrawable makePillBg(int fillColor, int strokeColor, int radiusPx) {
        GradientDrawable gd = new GradientDrawable();
        gd.setShape(GradientDrawable.RECTANGLE);
        gd.setCornerRadius(radiusPx);
        gd.setColor(fillColor);
        gd.setStroke(2, strokeColor);
        return gd;
    }

    private static int dp(android.content.Context ctx, int value) {
        return (int) TypedValue.applyDimension(
                TypedValue.COMPLEX_UNIT_DIP, value, ctx.getResources().getDisplayMetrics());
    }
}
