package com.mohamedazri.deskboard;

import android.content.Context;

final class BuildInfo {
    private BuildInfo() {}

    /** The app's version (the laptop app version it was built with), e.g. "1.3.0". */
    static String versionName(Context ctx) {
        try {
            return ctx.getPackageManager().getPackageInfo(ctx.getPackageName(), 0).versionName;
        } catch (Exception e) {
            return "?";
        }
    }
}
