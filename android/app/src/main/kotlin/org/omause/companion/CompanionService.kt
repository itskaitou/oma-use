// SPDX-License-Identifier: MIT
package org.omause.companion

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.app.ActivityOptions
import android.content.ComponentName
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.Path
import android.graphics.PixelFormat
import android.graphics.Point
import android.graphics.Rect
import android.hardware.display.DisplayManager
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.util.Log
import android.view.Display
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityWindowInfo
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.util.concurrent.CompletableFuture
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutionException
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException

class ApiError(private val status: Int, message: String) : Exception(message) {
    fun response() = Response(status, JSONObject().put("ok", false).put("error", message).toString().toByteArray())
}

/** Reads the screen and acts on it for a computer that has the token. The protocol is in PROTOCOL.md. */
class CompanionService : AccessibilityService() {
    private class Reading(val seq: Int, val screen: Screen)

    private val main = Handler(Looper.getMainLooper())
    private val lock = Any()
    private val activities = ConcurrentHashMap<Int, ComponentName>()
    private val readings = HashMap<Int, Reading>()
    private lateinit var token: Token
    private var server: HttpServer? = null
    private var seq = 0
    private var dot: View? = null
    private val hideDot = Runnable { dot?.visibility = View.GONE }

    override fun onServiceConnected() {
        token = Token(this)
        val made = HttpServer(PORT, ::answer)
        try {
            made.start()
            server = made
        } catch (e: IOException) {
            Log.e(TAG, "Port $PORT is taken", e)
        }
        addDot()
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent) {
        if (event.eventType != AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED) return
        val name = ComponentName(event.packageName?.toString() ?: return, event.className?.toString() ?: return)
        val display = if (android.os.Build.VERSION.SDK_INT >= 34) event.displayId else Display.DEFAULT_DISPLAY
        // Dialogs and menus send this event too, with the name of a view.
        if (runCatching { packageManager.getActivityInfo(name, 0) }.isSuccess) activities[display] = name
    }

    override fun onInterrupt() = Unit

    override fun onDestroy() {
        server?.stop()
        dot?.let { getSystemService(WindowManager::class.java).removeView(it) }
        super.onDestroy()
    }

    // ---------- requests ----------

    private fun answer(r: Request): Response {
        // A web page in a browser on this phone could reach the port too; it can't set this header without asking first.
        if (!token.matches(r.headers["authorization"])) throw ApiError(401, "token")
        return when ("${r.method} ${r.path}") {
            "GET /v1/health" -> json(JSONObject().put("name", "oma-use-companion").put("protocol", 1).put("displays", JSONArray(windowsByDisplay().keys.sorted())))
            "GET /v1/screen" -> screen(number(r, "display", 0))
            "GET /v1/frame.jpg" -> Response(200, frame(number(r, "display", 0), number(r, "w", 720).coerceIn(160, 2160), number(r, "q", 70).coerceIn(20, 95)), "image/jpeg")
            "GET /v1/apps" -> json(JSONObject().put("apps", apps()))
            "POST /v1/act" -> {
                val body = try {
                    JSONObject(r.body)
                } catch (_: JSONException) {
                    throw ApiError(400, "no JSON")
                }
                synchronized(lock) { act(body) }
                json(JSONObject())
            }
            else -> throw ApiError(404, "no such address")
        }
    }

    private fun json(o: JSONObject) = Response(200, o.put("ok", true).toString().toByteArray())

    private fun number(r: Request, name: String, usual: Int) =
        r.query[name]?.let { it.toIntOrNull() ?: throw ApiError(400, "$name is no number") } ?: usual

    // ---------- reading ----------

    private fun windowsByDisplay(): Map<Int, List<AccessibilityWindowInfo>> {
        val all = windowsOnAllDisplays
        return (0 until all.size()).associate { all.keyAt(it) to all.valueAt(it) }
    }

    private fun sizeOf(display: Int): Point {
        val d = getSystemService(DisplayManager::class.java).getDisplay(display) ?: throw ApiError(404, "no display $display")
        @Suppress("DEPRECATION")
        return Point().also(d::getRealSize)
    }

    private fun screen(display: Int): Response = synchronized(lock) {
        val size = sizeOf(display)
        val windows = windowsByDisplay()[display] ?: throw ApiError(404, "display $display can't be read")
        val reading = Reading(++seq, Screen(windows, packageName))
        readings[display] = reading
        val apps = windows.filter { it.type == AccessibilityWindowInfo.TYPE_APPLICATION }
        val front = (apps.firstOrNull { it.isActive } ?: apps.maxByOrNull { it.layer } ?: windows.firstOrNull { it.isActive })?.root?.packageName?.toString().orEmpty()
        val keyboard = Settings.Secure.getString(contentResolver, Settings.Secure.DEFAULT_INPUT_METHOD).orEmpty().substringBefore('/')
        json(
            JSONObject().put("display", display).put("width", size.x).put("height", size.y).put("seq", reading.seq)
                .put("package", front).put("activity", activities[display]?.takeIf { it.packageName == front }?.className.orEmpty())
                .put("keyboard", keyboard).put("xml", reading.screen.xml),
        )
    }

    private fun frame(display: Int, width: Int, quality: Int): ByteArray {
        sizeOf(display)
        val shot = CompletableFuture<Bitmap>()
        takeScreenshot(display, Runnable::run, object : TakeScreenshotCallback {
            override fun onSuccess(result: ScreenshotResult) {
                result.hardwareBuffer.use { buffer ->
                    val picture = Bitmap.wrapHardwareBuffer(buffer, result.colorSpace)?.copy(Bitmap.Config.ARGB_8888, false)
                    if (picture != null) shot.complete(picture) else shot.completeExceptionally(IOException("empty"))
                }
            }

            override fun onFailure(errorCode: Int) {
                shot.completeExceptionally(IOException("$errorCode"))
            }
        })
        val picture = try {
            shot.get(5, TimeUnit.SECONDS)
        } catch (e: ExecutionException) {
            throw ApiError(503, "no picture (${e.cause?.message}); Android allows about three a second")
        } catch (_: TimeoutException) {
            throw ApiError(503, "no picture in time")
        }
        val small = if (picture.width <= width) picture else Bitmap.createScaledBitmap(picture, width, picture.height * width / picture.width, true)
        return ByteArrayOutputStream().also { small.compress(Bitmap.CompressFormat.JPEG, quality, it) }.toByteArray()
    }

    private fun starters() = packageManager.queryIntentActivities(Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER), 0)

    private fun apps() = JSONArray(
        starters().distinctBy { it.activityInfo.packageName }
            .map { JSONObject().put("package", it.activityInfo.packageName).put("label", it.loadLabel(packageManager).toString()) },
    )

    // ---------- acting ----------

    private fun act(a: JSONObject) {
        val display = a.optInt("display", 0)
        val size = sizeOf(display)
        val node = named(a, display)
        showDot()
        when (a.optString("action")) {
            "tap" -> if (node == null || !node.performAction(AccessibilityNodeInfo.ACTION_CLICK)) touch(display, size, a, TAP_MS)
            "long_press" -> if (node == null || !node.performAction(AccessibilityNodeInfo.ACTION_LONG_CLICK)) touch(display, size, a, LONG_MS)
            "set_text" -> setText(node ?: throw ApiError(400, "set_text needs a node"), a.optString("text"))
            "enter" -> {
                val field = node ?: throw ApiError(400, "enter needs a node")
                field.refresh()
                must(field.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.id), "the field takes no enter")
            }
            "scroll" -> scroll(display, size, node, a)
            "back" -> back(display)
            "open_app" -> open(a.optString("package"), display)
            else -> throw ApiError(400, "no such action")
        }
    }

    /** The node an action names. 409 when it belongs to an older reading, or is not what it was. */
    private fun named(a: JSONObject, display: Int): AccessibilityNodeInfo? {
        if (!a.has("node")) return null
        val reading = readings[display]
        if (reading == null || reading.seq != a.optInt("seq", -1)) throw ApiError(409, "stale")
        val node = reading.screen.nodes.getOrNull(a.optInt("node", -1)) ?: throw ApiError(400, "no such node")
        val name = node.text?.toString() to node.contentDescription?.toString()
        val box = Rect().also(node::getBoundsInScreen)
        val still = node.refresh() && node.isVisibleToUser && Rect().also(node::getBoundsInScreen) == box
        if (!still || !node.isEditable && (node.text?.toString() to node.contentDescription?.toString()) != name) throw ApiError(409, "stale")
        return node
    }

    /** Puts text in a field without focus, so no keyboard comes up. */
    private fun setText(node: AccessibilityNodeInfo, text: String) {
        if (node.isPassword) throw ApiError(403, "passwords are typed by you")
        val args = Bundle().apply { putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text) }
        must(node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args), "the field takes no text")
    }

    private fun scroll(display: Int, size: Point, node: AccessibilityNodeInfo?, a: JSONObject) {
        val action = when (a.optString("direction")) {
            "down" -> AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_DOWN
            "up" -> AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_UP
            "right" -> AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_RIGHT
            "left" -> AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_LEFT
            else -> throw ApiError(400, "direction is up, down, left or right")
        }
        if (node != null && action in node.actionList && node.performAction(action.id)) return
        val from = place(size, a, "x", "y")
        val to = place(size, a, "x2", "y2")
        gesture(display, Path().apply { moveTo(from.x.toFloat(), from.y.toFloat()); lineTo(to.x.toFloat(), to.y.toFloat()) }, SWIPE_MS)
    }

    private fun touch(display: Int, size: Point, a: JSONObject, ms: Long) {
        val at = place(size, a, "x", "y")
        gesture(display, Path().apply { moveTo(at.x.toFloat(), at.y.toFloat()) }, ms)
    }

    private fun place(size: Point, a: JSONObject, x: String, y: String): Point {
        val p = Point(a.optInt(x, -1), a.optInt(y, -1))
        if (p.x !in 0 until size.x || p.y !in 0 until size.y) throw ApiError(400, "$x and $y are not on the display")
        return p
    }

    private fun gesture(display: Int, path: Path, ms: Long) {
        val done = CompletableFuture<Boolean>()
        val g = GestureDescription.Builder().setDisplayId(display).addStroke(GestureDescription.StrokeDescription(path, 0, ms)).build()
        val sent = dispatchGesture(g, object : GestureResultCallback() {
            override fun onCompleted(gestureDescription: GestureDescription?) { done.complete(true) }
            override fun onCancelled(gestureDescription: GestureDescription?) { done.complete(false) }
        }, main)
        val ok = try {
            sent && done.get(ms + 2000, TimeUnit.MILLISECONDS)
        } catch (_: TimeoutException) {
            false
        }
        must(ok, "the touch was cut short")
    }

    private fun back(display: Int) {
        // Android's Back goes to the display used last, which need not be the one that is meant.
        if (display != Display.DEFAULT_DISPLAY) throw ApiError(501, "an accessibility service can press Back only on the phone's own screen")
        must(performGlobalAction(GLOBAL_ACTION_BACK), "Back did not work")
    }

    private fun open(name: String, display: Int) {
        val app = starters().firstOrNull { it.activityInfo.packageName == name } ?: throw ApiError(400, "no such app")
        val intent = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
            .setComponent(ComponentName(name, app.activityInfo.name)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        try {
            startActivity(intent, ActivityOptions.makeBasic().setLaunchDisplayId(display).toBundle())
        } catch (_: SecurityException) {
            throw ApiError(403, "Android does not let this app start others on that display")
        }
    }

    private fun must(ok: Boolean, otherwise: String) {
        if (!ok) throw ApiError(500, otherwise)
    }

    // ---------- the dot ----------

    private fun addDot() {
        val side = (12 * resources.displayMetrics.density).toInt()
        val flags = WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE
        val at = WindowManager.LayoutParams(side, side, WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY, flags, PixelFormat.TRANSLUCENT)
        at.gravity = Gravity.TOP or Gravity.END
        at.x = side
        at.y = side
        dot = View(this).apply { setBackgroundResource(R.drawable.indicator); visibility = View.GONE }
        getSystemService(WindowManager::class.java).addView(dot, at)
    }

    private fun showDot() {
        main.post {
            dot?.visibility = View.VISIBLE
            main.removeCallbacks(hideDot)
            main.postDelayed(hideDot, DOT_MS)
        }
    }

    private companion object {
        const val TAG = "oma-use"
        const val PORT = 8791
        const val TAP_MS = 50L
        const val LONG_MS = 700L
        const val SWIPE_MS = 350L
        const val DOT_MS = 3000L
    }
}
