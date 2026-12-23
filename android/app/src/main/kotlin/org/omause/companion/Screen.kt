// SPDX-License-Identifier: MIT
package org.omause.companion

import android.graphics.Rect
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityWindowInfo

/**
 * One reading of a display: its XML, and the nodes in it by number, so that an action can name one of them.
 * The attributes are the ones `uiautomator dump` writes, plus editable, hint, visible-to-user and node.
 */
class Screen(windows: List<AccessibilityWindowInfo>, private val ownPackage: String) {
    val nodes = ArrayList<AccessibilityNodeInfo>()
    val xml: String

    init {
        val out = StringBuilder(32_768).append("<screen>")
        // Bottom window first, so that the text comes in the order it is stacked.
        for (window in windows.sortedBy { it.layer }) {
            val type = when (window.type) {
                AccessibilityWindowInfo.TYPE_INPUT_METHOD -> "ime"
                AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY -> "accessibility_overlay"
                AccessibilityWindowInfo.TYPE_SYSTEM -> "system"
                AccessibilityWindowInfo.TYPE_APPLICATION -> "application"
                else -> "other"
            }
            val box = Rect().also(window::getBoundsInScreen)
            out.append("<window type=\"").append(type).append("\" bounds=\"").append(box.toShortString()).append("\">")
            // The keyboard's keys and our own dot are nobody's business; that they are there is enough.
            if (type != "ime" && type != "accessibility_overlay") window.root?.let { append(out, it, 0) }
            out.append("</window>")
        }
        xml = out.append("</screen>").toString()
    }

    private fun append(out: StringBuilder, node: AccessibilityNodeInfo, depth: Int) {
        if (nodes.size >= MAX_NODES || depth > MAX_DEPTH || !node.isVisibleToUser) return
        if (node.packageName == ownPackage) return // the token may be on it
        val box = Rect().also(node::getBoundsInScreen)
        out.append("<node node=\"").append(nodes.size).append('"')
        nodes += node
        // What is in a password field never leaves the phone, not even as dots.
        text(out, "text", if (node.isPassword) null else node.text)
        text(out, "hint", node.hintText)
        text(out, "content-desc", node.contentDescription)
        text(out, "resource-id", node.viewIdResourceName)
        text(out, "class", node.className)
        text(out, "package", node.packageName)
        flag(out, "clickable", node.isClickable)
        flag(out, "long-clickable", node.isLongClickable)
        flag(out, "editable", node.isEditable)
        flag(out, "scrollable", node.isScrollable)
        flag(out, "checkable", node.isCheckable)
        @Suppress("DEPRECATION")
        flag(out, "checked", node.isChecked)
        flag(out, "selected", node.isSelected)
        flag(out, "focused", node.isFocused)
        flag(out, "password", node.isPassword)
        if (!node.isEnabled) out.append(" enabled=\"false\"")
        out.append(" bounds=\"").append(box.toShortString()).append("\">")
        for (i in 0 until node.childCount) node.getChild(i)?.let { append(out, it, depth + 1) }
        out.append("</node>")
    }

    private fun flag(out: StringBuilder, name: String, on: Boolean) {
        if (on) out.append(' ').append(name).append("=\"true\"")
    }

    private fun text(out: StringBuilder, name: String, value: CharSequence?) {
        if (value.isNullOrEmpty()) return
        out.append(' ').append(name).append("=\"")
        var i = 0
        val end = minOf(value.length, MAX_TEXT)
        while (i < end) {
            val c = value[i]
            when {
                c == '&' -> out.append("&amp;")
                c == '<' -> out.append("&lt;")
                c == '>' -> out.append("&gt;")
                c == '"' -> out.append("&quot;")
                c == '\n' || c == '\t' -> out.append(' ')
                c.isHighSurrogate() && i + 1 < end && value[i + 1].isLowSurrogate() -> out.append(c).append(value[++i])
                c.isSurrogate() || c < ' ' || c == '\uFFFE' || c == '\uFFFF' -> Unit // not allowed in XML
                else -> out.append(c)
            }
            i++
        }
        out.append('"')
    }

    private companion object {
        const val MAX_NODES = 4000
        const val MAX_DEPTH = 80
        const val MAX_TEXT = 2000
    }
}
