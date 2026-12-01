package com.solar.launcher;

import android.annotation.SuppressLint;
import android.content.Context;
import android.net.wifi.ScanResult;
import android.net.wifi.WifiInfo;
import android.net.wifi.WifiManager;
import android.widget.Toast;

import java.util.ArrayList;
import java.util.List;
import java.util.TreeSet;

/**
 * Wi-Fi scan list for the system overlay — open/saved connect stays in-overlay; secured nets toast.
 */
public final class OverlayWifiTierHelper {

    public static final class Row {
        public final String label;
        public final String stateText;
        public final boolean header;
        /** Non-null for SSID rows the user can activate. */
        public final String ssid;
        public final boolean toggleRow;

        Row(String label, String stateText, boolean header, String ssid, boolean toggleRow) {
            this.label = label;
            this.stateText = stateText;
            this.header = header;
            this.ssid = ssid;
            this.toggleRow = toggleRow;
        }
    }

    private static final int MAX_SCANNED = 20;

    /** Rows for the overlay list, delivered on the main thread. */
    public interface RowsCallback {
        void onRows(List<Row> rows);
    }

    private OverlayWifiTierHelper() {}

    /**
     * UI-safe row builder: scan + row assembly on a worker, rows back on the main thread.
     *
     * <p>Layman: {@code getScanResults()} blocks the overlay's UI thread for seconds on the Y1.
     * The modal tier used to call it inline, so opening the Wi-Fi chip froze the whole menu.
     */
    public static void buildRowsAsync(final Context ctx, final RowsCallback callback) {
        if (ctx == null || callback == null) return;
        new Thread(new Runnable() {
            @Override
            public void run() {
                final List<Row> rows = buildRows(ctx);
                new android.os.Handler(android.os.Looper.getMainLooper()).post(new Runnable() {
                    @Override
                    public void run() {
                        callback.onRows(rows);
                    }
                });
            }
        }, "OverlayWifiScanRows").start();
    }

    @SuppressLint("MissingPermission")
    public static void requestScan(Context ctx) {
        try {
            WifiManager wm = wifi(ctx);
            if (wm != null && wm.isWifiEnabled()) {
                wm.startScan();
            }
        } catch (Exception ignored) {}
    }

    @SuppressLint("MissingPermission")
    public static List<Row> buildRows(Context ctx) {
        ArrayList<Row> rows = new ArrayList<Row>();
        WifiManager wm = wifi(ctx);
        // Silent NTP/diag wake: report Off so overlay quick Wi‑Fi matches main UI.
        boolean on = wm != null && wm.isWifiEnabled() && !SolarSilentWifi.isUiHidden();
        rows.add(new Row(ctx.getString(on ? R.string.context_wifi_on : R.string.context_wifi_off),
                null, false, null, true));
        if (wm == null || !on) {
            return rows;
        }
        TreeSet<String> connected = new TreeSet<String>(String.CASE_INSENSITIVE_ORDER);
        TreeSet<String> scanned = new TreeSet<String>(String.CASE_INSENSITIVE_ORDER);
        try {
            List<ScanResult> results = wm.getScanResults();
            String connectedSsid = connectedSsid(wm);
            if (results != null) {
                for (ScanResult result : results) {
                    if (result.SSID == null || result.SSID.isEmpty()
                            || WifiScanFilter.isHiddenSsid(result.SSID)) {
                        continue;
                    }
                    if (!connectedSsid.isEmpty() && result.SSID.equals(connectedSsid)) {
                        connected.add(result.SSID);
                    } else {
                        scanned.add(result.SSID);
                    }
                }
            }
            if (!connectedSsid.isEmpty() && connected.isEmpty()) {
                connected.add(connectedSsid);
            }
        } catch (Exception ignored) {}

        if (connected.isEmpty() && scanned.isEmpty()) {
            rows.add(new Row(ctx.getString(R.string.context_wifi_scanning), null, false, null, false));
            return rows;
        }
        if (!connected.isEmpty()) {
            rows.add(new Row(ctx.getString(R.string.context_wifi_connected), null, true, null, false));
            for (String ssid : connected) {
                rows.add(new Row(ssid, null, false, ssid, false));
            }
        }
        if (!scanned.isEmpty()) {
            rows.add(new Row(ctx.getString(R.string.status_wifi_networks), null, true, null, false));
            int count = 0;
            for (String ssid : scanned) {
                if (count >= MAX_SCANNED) break;
                rows.add(new Row(ssid, null, false, ssid, false));
                count++;
            }
        }
        return rows;
    }

    /** Connect from overlay list — {@code onPasswordHandoff} opens Solar keyboard when credentials are required. */
    public static void connect(Context ctx, final String ssid, final Runnable onRefresh,
            final Runnable onPasswordHandoff) {
        if (ctx == null || ssid == null || ssid.isEmpty()) return;
        Toast.makeText(ctx, ctx.getString(R.string.toast_wifi_connecting, ssid), Toast.LENGTH_SHORT).show();
        final Context app = ctx.getApplicationContext();
        // deciding open-vs-locked needs one more getScanResults(). on the tap. on the UI thread.
        // which is exactly the "I tapped my network and the player died" report. worker it is.
        new Thread(new Runnable() {
            @Override
            public void run() {
                final boolean open = isOpenNetwork(app, ssid);
                WifiConnector.connectFromMenu(app, ssid, open, null,
                        new WifiConnector.MenuCallback() {
                            @Override
                            public void onNeedPassword() {
                                if (onPasswordHandoff != null) {
                                    onPasswordHandoff.run();
                                } else {
                                    Toast.makeText(app, app.getString(R.string.overlay_wifi_need_password),
                                            Toast.LENGTH_LONG).show();
                                }
                            }

                            @Override
                            public void onComplete(boolean success) {
                                if (onRefresh != null) {
                                    onRefresh.run();
                                }
                            }
                        });
            }
        }, "OverlayWifiConnect").start();
    }

    @SuppressLint("MissingPermission")
    private static boolean isOpenNetwork(Context ctx, String ssid) {
        try {
            WifiManager wm = wifi(ctx);
            if (wm == null) return false;
            List<ScanResult> results = wm.getScanResults();
            if (results == null) return false;
            for (ScanResult r : results) {
                if (ssid.equals(r.SSID)) {
                    return r.capabilities == null
                            || (!r.capabilities.contains("WEP")
                            && !r.capabilities.contains("WPA")
                            && !r.capabilities.contains("PSK"));
                }
            }
        } catch (Exception ignored) {}
        return false;
    }

    /** Live association name — empty when the platform reports a phantom hex placeholder. */
    @SuppressLint("MissingPermission")
    private static String connectedSsid(WifiManager wm) {
        try {
            WifiInfo info = wm.getConnectionInfo();
            if (info != null) {
                return WifiScanFilter.displayableConnectedSsid(info.getSSID());
            }
        } catch (Exception ignored) {}
        return "";
    }

    private static WifiManager wifi(Context ctx) {
        return (WifiManager) ctx.getApplicationContext().getSystemService(Context.WIFI_SERVICE);
    }
}
