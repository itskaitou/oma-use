# oma-use companion for Android

A small accessibility service, in plain Kotlin without libraries, that lets `oma-use android` on your computer read the screen and act on it. Android 11 or newer. MIT, like the rest of oma-use.

It builds, and Android's lint finds no errors. It has not been tried on a phone yet: treat it as a starting point.

## Build and set up
```bash
cd android
gradle :app:assembleDebug            # needs the Android SDK (platform 36); tried with Gradle 9.9.3, there is no wrapper here
adb -s SERIAL install app/build/outputs/apk/debug/app-debug.apk
adb -s SERIAL forward tcp:8791 tcp:8791
```
1. Open the app, press "Accessibility settings" and turn on "oma-use companion". Android may first ask you to allow restricted settings for an app that did not come from a store.
2. Press "Show the token" and save it on your computer in a file only you can read (`chmod 600`).
3. `oma-use android --companion http://127.0.0.1:8791 --token-file FILE screen`

## What it can and can't do
- It reads all windows of a display, puts text in a field without opening the keyboard, taps, scrolls, goes back and opens apps.
- It can use a display other than the phone's own when that display already exists and Android lets it. It can't make one: apps only start on a virtual display that a privileged program made, such as one started over ADB. Android's Back action can't be aimed at a display either, so `back` works on the phone's own screen only.
- Pictures are limited to about three a second by Android, and apps that protect their screen come out black.

## Safety
- It listens on 127.0.0.1 only, and every request needs the 256-bit token. Whoever has the token can use your phone, so make a new one when in doubt.
- Password fields are never read or filled in. The app leaves out its own window, because the token may be on it.
- What may be pressed is decided on the computer, by `SafetyGuard`. This service carries out what it is told.
- A dot shows in the corner while something is done, and for three seconds after.

## Your own look
The dot is `app/src/main/res/drawable/indicator.xml`, shown at 12 dp. Put any drawable of yours there under the same name (`indicator.xml`, `.png` or `.webp`). It is also the app's icon.

The protocol is in [PROTOCOL.md](PROTOCOL.md).
