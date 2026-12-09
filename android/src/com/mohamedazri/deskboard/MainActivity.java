package com.mohamedazri.deskboard;

import android.app.Activity;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.net.Uri;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.TextView;

/**
 * The DeskBoard phone app: one full-screen WebView showing the dashboard the laptop serves at
 * http://localhost:8765 (the laptop forwards that port to the phone over the cable or wireless adb).
 *
 * - keeps the screen on, hides the status and navigation bars
 * - only ever opens the laptop's own page; any other link goes to the phone's browser
 * - the laptop starts it with the page address (including the dashboard key); it is remembered,
 *   so opening the app from its icon later goes straight back to the dashboard
 * - if the laptop isn't reachable, a "Laptop not connected" screen retries by itself
 * - if Android kills the page's renderer (low memory), the page is rebuilt instead of the app crashing
 * - the page can show real phone notifications (update available, reminders, laptop battery) through
 *   window.DeskBoardApp.notify(title, text)
 * - while on screen it holds a low-latency Wi-Fi lock: Android's Wi-Fi power saving otherwise adds
 *   40-1000 ms pauses, which is what makes steering and the touchpad lag over Wi-Fi
 */
public class MainActivity extends Activity {
    private static final String DEFAULT_URL = "http://localhost:8765/";
    private static final long RETRY_MS = 3000;

    private FrameLayout root;
    private WebView web;
    private TextView offline;
    private String url;
    private boolean failed;
    private WifiManager.WifiLock wifiLock;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Runnable retry = new Runnable() {
        @Override public void run() {
            if (failed && web != null) {
                failed = false;
                web.loadUrl(url);
            }
        }
    };

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        getWindow().getDecorView().setBackgroundColor(Color.rgb(7, 8, 12));

        root = new FrameLayout(this);
        root.setBackgroundColor(Color.rgb(7, 8, 12));
        offline = new TextView(this);
        offline.setText("Laptop not connected\n\nIs The DeskBoard running on the laptop?\nPlug in the USB cable, or wait for Wi-Fi.\n\nTrying again by itself...");
        offline.setTextColor(Color.rgb(139, 147, 167));
        offline.setTextSize(16);
        offline.setGravity(Gravity.CENTER);
        offline.setPadding(48, 48, 48, 48);
        offline.setVisibility(View.GONE);
        offline.setOnClickListener(new View.OnClickListener() {
            @Override public void onClick(View v) { handler.removeCallbacks(retry); retry.run(); }
        });
        setContentView(root);

        SharedPreferences prefs = getSharedPreferences("deskboard", MODE_PRIVATE);
        String fromLaptop = urlFrom(getIntent());
        url = fromLaptop != null ? fromLaptop : prefs.getString("url", DEFAULT_URL);
        if (fromLaptop != null) prefs.edit().putString("url", fromLaptop).apply();

        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission("android.permission.POST_NOTIFICATIONS") != PackageManager.PERMISSION_GRANTED
                && !prefs.getBoolean("asked_notifications", false)) {
            prefs.edit().putBoolean("asked_notifications", true).apply();   // ask once; Android remembers the answer
            requestPermissions(new String[] {"android.permission.POST_NOTIFICATIONS"}, 1);
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.KITKAT) WebView.setWebContentsDebuggingEnabled(true);
        buildWebView();
        web.loadUrl(url);
    }

    /** Only the laptop's own page is accepted (http on localhost) - another app can't point this window elsewhere. */
    private static String urlFrom(Intent intent) {
        Uri u = intent == null ? null : intent.getData();
        if (u == null || !"http".equals(u.getScheme())) return null;
        String host = u.getHost();
        return ("localhost".equals(host) || "127.0.0.1".equals(host)) ? u.toString() : null;
    }

    private static boolean isLaptopPage(Uri u) {
        String host = u.getHost();
        return "localhost".equals(host) || "127.0.0.1".equals(host);
    }

    private void buildWebView() {
        if (web != null) {
            root.removeView(web);
            web.destroy();
        }
        root.removeView(offline);
        web = new WebView(this);
        web.setBackgroundColor(Color.rgb(7, 8, 12));
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setTextZoom(100);                 // the phone's font size setting would break the card layout
        s.setSupportZoom(false);
        s.setUserAgentString(s.getUserAgentString() + " DeskBoardApp/" + BuildInfo.versionName(this));
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            web.setRendererPriorityPolicy(WebView.RENDERER_PRIORITY_IMPORTANT, false);
        }

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
                return openOutside(req.getUrl());
            }

            @Override
            @SuppressWarnings("deprecation")
            public boolean shouldOverrideUrlLoading(WebView view, String link) {
                return openOutside(Uri.parse(link));
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame()) showOffline();
            }

            @Override
            @SuppressWarnings("deprecation")
            public void onReceivedError(WebView view, int code, String desc, String failingUrl) {
                if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) showOffline();
            }

            @Override
            public void onPageFinished(WebView view, String link) {
                if (!failed) offline.setVisibility(View.GONE);
            }

            @Override
            public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
                // Android stopped the page (usually to free memory): rebuild it rather than crash the app
                handler.post(new Runnable() {
                    @Override public void run() { buildWebView(); web.loadUrl(url); }
                });
                return true;
            }
        });
        web.setWebChromeClient(new WebChromeClient());
        web.addJavascriptInterface(new Bridge(), "DeskBoardApp");   // only the laptop's own page is ever loaded
        root.addView(web, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
        root.addView(offline, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
    }

    /** What the dashboard page can ask the app for. */
    private final class Bridge {
        @JavascriptInterface
        public void notify(final String title, final String text) {
            handler.post(new Runnable() {
                @Override public void run() { showNotification(title, text); }
            });
        }
    }

    private int nextNoteId = 1;

    @SuppressWarnings("deprecation")
    private void showNotification(String title, String text) {
        try {
            NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
            if (nm == null) return;
            Notification.Builder b;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                nm.createNotificationChannel(new NotificationChannel("deskboard", "The DeskBoard", NotificationManager.IMPORTANCE_HIGH));
                b = new Notification.Builder(this, "deskboard");
            } else {
                b = new Notification.Builder(this);
            }
            Intent open = new Intent(this, MainActivity.class);
            open.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP);
            b.setSmallIcon(android.R.drawable.ic_popup_reminder)
                    .setContentTitle(title == null ? "The DeskBoard" : title)
                    .setContentText(text == null ? "" : text)
                    .setAutoCancel(true)
                    .setContentIntent(PendingIntent.getActivity(this, 0, open, PendingIntent.FLAG_IMMUTABLE));
            nm.notify(nextNoteId++, b.build());
        } catch (RuntimeException ignored) {
            // notifications switched off for the app - the page still shows its own message
        }
    }

    /** Links away from the laptop's page (Trakt, GitHub...) open in the phone's normal browser. */
    private boolean openOutside(Uri u) {
        if (isLaptopPage(u)) return false;
        String scheme = u.getScheme();
        if ("http".equals(scheme) || "https".equals(scheme)) {
            try {
                startActivity(new Intent(Intent.ACTION_VIEW, u));
            } catch (ActivityNotFoundException ignored) {
            }
        }
        return true;
    }

    private void showOffline() {
        failed = true;
        offline.setVisibility(View.VISIBLE);
        offline.bringToFront();
        handler.removeCallbacks(retry);
        handler.postDelayed(retry, RETRY_MS);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        String fromLaptop = urlFrom(intent);
        if (fromLaptop != null && !fromLaptop.equals(url)) {
            url = fromLaptop;
            getSharedPreferences("deskboard", MODE_PRIVATE).edit().putString("url", url).apply();
            failed = false;
            web.loadUrl(url);
        } else if (failed) {
            handler.removeCallbacks(retry);
            retry.run();   // the laptop just reconnected - try straight away
        }
    }

    @Override
    public void onBackPressed() {
        // the page uses Back to close its pop-ups; it never leaves the dashboard (use Home for that)
        if (web != null && web.canGoBack()) web.goBack();
        else moveTaskToBack(true);
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (web != null) web.onResume();
        hideBars();
        holdFastWifi(true);
    }

    @Override
    protected void onPause() {
        holdFastWifi(false);
        if (web != null) web.onPause();
        super.onPause();
    }

    /** Fast Wi-Fi only while the dashboard is on screen, so it costs no battery in the background. */
    @SuppressWarnings("deprecation")
    private void holdFastWifi(boolean on) {
        try {
            if (wifiLock == null) {
                WifiManager wm = (WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
                if (wm == null) return;
                int mode = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                        ? WifiManager.WIFI_MODE_FULL_LOW_LATENCY : WifiManager.WIFI_MODE_FULL_HIGH_PERF;
                wifiLock = wm.createWifiLock(mode, "deskboard:fast-wifi");
                wifiLock.setReferenceCounted(false);
            }
            if (on && !wifiLock.isHeld()) wifiLock.acquire();
            else if (!on && wifiLock.isHeld()) wifiLock.release();
        } catch (RuntimeException ignored) {
            // some phones refuse it - the app still works, just without the faster Wi-Fi
        }
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) hideBars();
    }

    @Override
    protected void onDestroy() {
        handler.removeCallbacks(retry);
        if (web != null) web.destroy();
        super.onDestroy();
    }

    @SuppressWarnings("deprecation")
    private void hideBars() {
        getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                        | View.SYSTEM_UI_FLAG_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                        | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN);
    }
}
