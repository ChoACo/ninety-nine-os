import fs from "fs";
import path from "path";

const root = process.cwd();
const repoRoot = path.resolve(root, "../..");
const manifestPath = path.join(root, "android/app/src/main/AndroidManifest.xml");
const resDir = path.join(root, "android/app/src/main/res");

if (!fs.existsSync(manifestPath)) {
  throw new Error(`AndroidManifest.xml not found at ${manifestPath}`);
}

let xml = fs.readFileSync(manifestPath, "utf8");
if (!xml.includes("android.permission.POST_NOTIFICATIONS")) {
  xml = xml.replace(
    "<application",
    '    <uses-permission android:name="android.permission.POST_NOTIFICATIONS" />\n\n    <application',
  );
}
if (!xml.includes("android.permission.CAMERA")) {
  xml = xml.replace(
    "<application",
    '    <uses-permission android:name="android.permission.CAMERA" />\n\n    <application',
  );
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
console.log("ANDROID_MANIFEST_AND_ICONS_PATCHED_OK");
