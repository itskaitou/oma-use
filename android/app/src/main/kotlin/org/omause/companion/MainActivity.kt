// SPDX-License-Identifier: MIT
package org.omause.companion

import android.app.Activity
import android.content.Intent
import android.os.Bundle
import android.provider.Settings
import android.view.WindowManager
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView

/** Says whether the service is on, and shows the token. */
class MainActivity : Activity() {
    private lateinit var state: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // The token must not end up in a screenshot, and Screen.kt leaves this app out of what it sends.
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        val pad = (24 * resources.displayMetrics.density).toInt()
        val token = Token(this)
        state = TextView(this)
        val shown = TextView(this).apply {
            typeface = android.graphics.Typeface.MONOSPACE
            setTextIsSelectable(true)
        }
        val column = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            fitsSystemWindows = true
            setPadding(pad, pad, pad, pad)
        }
        fun button(text: Int, press: () -> Unit) = Button(this).apply { setText(text); setOnClickListener { press() } }
        column.addView(state)
        column.addView(button(R.string.open_settings) { startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)) })
        column.addView(button(R.string.show_token) { shown.text = token.value() })
        column.addView(button(R.string.new_token) { shown.text = token.renew() })
        column.addView(shown)
        column.addView(TextView(this).apply { setText(R.string.token_hint) })
        setContentView(column)
    }

    override fun onResume() {
        super.onResume()
        val on = Settings.Secure.getString(contentResolver, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES).orEmpty().contains("$packageName/")
        state.setText(if (on) R.string.state_on else R.string.state_off)
    }
}
