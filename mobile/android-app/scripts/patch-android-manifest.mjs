import fs from "fs";
import path from "path";

const root = process.cwd();
const repoRoot = path.resolve(root, "../..");
const manifestPath = path.join(root, "android/app/src/main/AndroidManifest.xml");
const resDir = path.join(root, "android/app/src/main/res");
const gradlePath = path.join(root, "android/app/build.gradle");
const mainActivityPath = path.join(
  root,
  "android/app/src/main/java/store/ninetynine/os/MainActivity.java",
);

if (!fs.existsSync(manifestPath)) {
  throw new Error(`AndroidManifest.xml not found at ${manifestPath}`);
}

let xml = fs.readFileSync(manifestPath, "utf8");

const permissions = [
  '    <uses-permission android:name="android.permission.POST_NOTIFICATIONS" />',
  '    <uses-permission android:name="android.permission.CAMERA" />',
  '    <uses-permission android:name="android.permission.VIBRATE" />',
  '    <uses-permission android:name="android.permission.WAKE_LOCK" />',
  '    <uses-permission android:name="android.permission.ACCESS_NETWORK_STATE" />',
  '    <uses-permission android:name="android.permission.RECEIVE_BOOT_COMPLETED" />',
  '    <uses-permission android:name="android.permission.READ_MEDIA_IMAGES" />',
  '    <uses-permission android:name="android.permission.READ_EXTERNAL_STORAGE" android:maxSdkVersion="32" />',
  '    <uses-feature android:name="android.hardware.camera" android:required="false" />',
  '    <uses-feature android:name="android.hardware.camera.autofocus" android:required="false" />',
];

const missingPerms = permissions.filter((line) => {
  const m = line.match(/android:name="([^"]+)"/);
  return m ? !xml.includes(m[1]) : false;
});
if (missingPerms.length > 0) {
  xml = xml.replace("<application", `${missingPerms.join("\n")}\n\n    <application`);
}

if (!xml.includes("default_notification_channel_id")) {
  xml = xml.replace(
    "</application>",
    `        <meta-data
            android:name="com.google.firebase.messaging.default_notification_channel_id"
            android:value="nnos_urgent_popup" />
        <meta-data
            android:name="com.google.firebase.messaging.default_notification_icon"
            android:resource="@drawable/ic_stat_nnos" />
    </application>`,
  );
}
fs.writeFileSync(manifestPath, xml, "utf8");

// Patch MainActivity.java to create Android IMPORTANCE_HIGH heads-up popup channel at native startup
if (fs.existsSync(mainActivityPath)) {
  const nativeMainActivity = `package store.ninetynine.os;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.media.AudioAttributes;
import android.media.RingtoneManager;
import android.os.Build;
import android.os.Bundle;
import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    @Override
    public void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        createHighPriorityNotificationChannel();
    }

    private void createHighPriorityNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = new NotificationChannel(
                "nnos_urgent_popup",
                "99 OS 실시간 팝업 알림",
                NotificationManager.IMPORTANCE_HIGH
            );
            channel.setDescription("판매완료 · 픽업 대기 · 긴급 운영 알림 (상단 팝업 및 소리)");
            channel.enableVibration(true);
            channel.setVibrationPattern(new long[]{0, 220, 100, 220, 100, 280});
            channel.enableLights(true);
            channel.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
            AudioAttributes audioAttr = new AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_NOTIFICATION)
                .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                .build();
            channel.setSound(RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION), audioAttr);
            NotificationManager manager = getSystemService(NotificationManager.class);
            if (manager != null) {
                manager.createNotificationChannel(channel);
            }
        }
    }
}
`;
  fs.writeFileSync(mainActivityPath, nativeMainActivity, "utf8");
}

// Bump versionCode / versionName in build.gradle for seamless in-place APK upgrades
if (fs.existsSync(gradlePath)) {
  let gradle = fs.readFileSync(gradlePath, "utf8");
  const verCode = Number(process.env.ANDROID_VERSION_CODE || 2);
  const verName = String(process.env.ANDROID_VERSION_NAME || "1.1.0").trim();
  gradle = gradle.replace(/versionCode\s+\d+/, `versionCode ${Math.max(2, verCode)}`);
  gradle = gradle.replace(/versionName\s+"[^"]+"/, `versionName "${verName}"`);
  fs.writeFileSync(gradlePath, gradle, "utf8");
}

// Copy 99 monochrome status-bar icon & launcher icon
const badgeSrc = path.join(repoRoot, "src/nnos/hub/web/icons/badge-96.png");
const launcherSrc = path.join(repoRoot, "src/nnos/hub/web/icons/pickup-192.png");
const drawableDir = path.join(resDir, "drawable");
fs.mkdirSync(drawableDir, { recursive: true });
if (fs.existsSync(badgeSrc)) {
  fs.copyFileSync(badgeSrc, path.join(drawableDir, "ic_stat_nnos.png"));
}
if (fs.existsSync(launcherSrc)) {
  for (const density of ["mipmap-mdpi", "mipmap-hdpi", "mipmap-xhdpi", "mipmap-xxhdpi", "mipmap-xxxhdpi"]) {
    const dir = path.join(resDir, density);
    if (fs.existsSync(dir)) {
      fs.copyFileSync(launcherSrc, path.join(dir, "ic_launcher.png"));
      fs.copyFileSync(launcherSrc, path.join(dir, "ic_launcher_round.png"));
      fs.copyFileSync(launcherSrc, path.join(dir, "ic_launcher_foreground.png"));
    }
  }
}
console.log("ANDROID_MANIFEST_MAINACTIVITY_VERSION_AND_ICONS_PATCHED_OK");
