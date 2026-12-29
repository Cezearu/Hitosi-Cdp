package com.hitosi.skyleap;

import android.app.Activity;
import android.app.Application;
import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.webkit.WebView;

import org.json.JSONObject;

import java.lang.ref.WeakReference;
import java.util.concurrent.atomic.AtomicBoolean;

import de.robv.android.xposed.IXposedHookLoadPackage;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;
import de.robv.android.xposed.XposedHelpers;
import de.robv.android.xposed.callbacks.XC_LoadPackage;

/**
 * HitosiCDP embedded Xposed module for Android SkyLeap (com.dena.skyleap).
 *
 * Capabilities (P1):
 *   1. Enables Android WebView remote debugging (supports both USB/Wireless ADB -> PC HitosiCDP
 *      and in-process LocalSocket self-connect with zero JS injection).
 *   2. Offline high-difficulty raid packet recording (100% HitosiCDP raw_packets.jsonl schema).
 *   3. Optional safe auto-reload after attack/skill response flushed to disk (with toggles).
 *   4. Public-IP / LAN HTTPS gzip upload with scoped certificate pinning to PC HitosiCDP.
 */
public final class HitosiSkyLeapModule implements IXposedHookLoadPackage {
    private static final String TARGET_PKG = "com.dena.skyleap";
    private static final String LOG_TAG = "[HitosiSkyLeap] ";

    private static final AtomicBoolean initialized = new AtomicBoolean(false);
    private static final Handler mainHandler = new Handler(Looper.getMainLooper());

    private static volatile HitosiConfig config;
    private static volatile BattleRecordStore store;
    private static volatile SyncUploader uploader;
    private static volatile LocalCdpClient cdpClient;
    private static volatile FloatingOverlayUi overlayUi;
    private static volatile WeakReference<WebView> activeWebViewRef = new WeakReference<>(null);

    @Override
    public void handleLoadPackage(XC_LoadPackage.LoadPackageParam lpparam) {
        if (lpparam == null || !TARGET_PKG.equals(lpparam.packageName)) return;
        // Skip isolated WebView sandboxed renderer processes
        if (lpparam.processName != null && lpparam.processName.contains(":")) return;

        XposedBridge.log(LOG_TAG + "Loading into " + lpparam.packageName + " (" + lpparam.processName + ")");

        // 1. Hook Application.onCreate to bootstrap recorder + CDP
        try {
            XposedHelpers.findAndHookMethod(
                    Application.class,
                    "onCreate",
                    new XC_MethodHook() {
                        @Override
                        protected void afterHookedMethod(MethodHookParam param) {
                            try {
                                bootstrap((Context) param.thisObject);
                            } catch (Throwable t) {
                                XposedBridge.log(LOG_TAG + "bootstrap error: " + t);
                            }
                        }
                    }
            );
        } catch (Throwable t) {
            XposedBridge.log(LOG_TAG + "hook Application.onCreate failed: " + t);
        }

        // 2. Hook WebView constructors to enforce debugging & capture active WebView for safe reload
        try {
            XposedBridge.hookAllConstructors(WebView.class, new XC_MethodHook() {
                @Override
                protected void afterHookedMethod(MethodHookParam param) {
                    try {
                        WebView wv = (WebView) param.thisObject;
                        activeWebViewRef = new WeakReference<>(wv);
                        enableWebViewDebuggingSafe();
                        if (!initialized.get() && wv != null && wv.getContext() != null) {
                            bootstrap(wv.getContext());
                        }
                    } catch (Throwable ignored) {}
                }
            });
        } catch (Throwable t) {
            XposedBridge.log(LOG_TAG + "hook WebView ctor failed: " + t);
        }

        // 3. Hook Activity.onResume to attach compact floating pill
        try {
            XposedHelpers.findAndHookMethod(
                    Activity.class,
                    "onResume",
                    new XC_MethodHook() {
                        @Override
                        protected void afterHookedMethod(MethodHookParam param) {
                            try {
                                Activity act = (Activity) param.thisObject;
                                if (!initialized.get() && act != null) {
                                    bootstrap(act.getApplicationContext());
                                }
                                if (overlayUi != null) {
                                    overlayUi.attachToActivity(act);
                                }
                            } catch (Throwable ignored) {}
                        }
                    }
            );
        } catch (Throwable t) {
            XposedBridge.log(LOG_TAG + "hook Activity.onResume failed: " + t);
        }
    }

    private static void enableWebViewDebuggingSafe() {
        Runnable task = () -> {
            try {
                WebView.setWebContentsDebuggingEnabled(true);
            } catch (Throwable t) {
                XposedBridge.log(LOG_TAG + "setWebContentsDebuggingEnabled error: " + t);
            }
        };
        if (Looper.myLooper() == Looper.getMainLooper()) {
            task.run();
        } else {
            mainHandler.post(task);
        }
    }

    private static void bootstrap(Context context) {
        if (context == null || !initialized.compareAndSet(false, true)) return;
        enableWebViewDebuggingSafe();

        final Context appCtx = context.getApplicationContext();
        config = new HitosiConfig(appCtx);

        store = new BattleRecordStore(appCtx, config, new BattleRecordStore.Callbacks() {
            @Override
            public void onStateUpdated() {
                if (overlayUi != null) overlayUi.refreshPill();
            }

            @Override
            public void onScheduleAutoReload(String raidId, String kind, int delayMs) {
                mainHandler.postDelayed(() -> performSafeReload(raidId), Math.max(0, delayMs));
            }

            @Override
            public void onRecordReadyForUpload(String raidId) {
                if (uploader != null) {
                    uploader.uploadRaidAsync(raidId, (ok, msg) -> {
                        XposedBridge.log(LOG_TAG + "Auto-upload " + raidId + " -> " + msg);
                        if (overlayUi != null) overlayUi.refreshPill();
                    });
                }
            }
        });

        uploader = new SyncUploader(config, store);

        cdpClient = new LocalCdpClient(new LocalCdpClient.Listener() {
            @Override
            public void onApiJson(String url, String path, String requestBody, JSONObject responseJson) {
                store.onApiJson(url, path, requestBody, responseJson);
            }

            @Override
            public void onWsFrame(String payload) {
                store.onWsFrame(payload);
            }

            @Override
            public void onUrlChanged(String newUrl, String newHash) {
                store.onUrlChanged(newUrl, newHash);
            }

            @Override
            public void onStatusChanged(String status) {
                XposedBridge.log(LOG_TAG + "CDP status: " + status);
                if (overlayUi != null) overlayUi.refreshPill();
            }
        });

        overlayUi = new FloatingOverlayUi(config, cdpClient, store, uploader);
        cdpClient.start();
        XposedBridge.log(LOG_TAG + "Bootstrapped successfully (records=" + store.getRootDir() + ")");
    }

    private static void performSafeReload(String expectedRaidId) {
        try {
            // Double-check live URL before reloading
            WebView wv = activeWebViewRef.get();
            if (wv != null) {
                String url = wv.getUrl();
                if (url != null) {
                    if (!url.contains("#raid") || url.contains("#result")) return;
                    if (expectedRaidId != null && !expectedRaidId.isEmpty() && !url.contains("/" + expectedRaidId)) {
                        return;
                    }
                }
                wv.reload();
                return;
            }
            if (cdpClient != null) {
                cdpClient.sendPageReload();
            }
        } catch (Throwable t) {
            XposedBridge.log(LOG_TAG + "performSafeReload error: " + t);
        }
    }
}
