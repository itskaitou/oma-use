// SPDX-License-Identifier: MIT
package org.omause.companion

import android.content.Context
import android.util.Base64
import java.security.MessageDigest
import java.security.SecureRandom

/** The 256-bit secret a computer has to know. It stays in this app's private storage. */
class Token(context: Context) {
    private val prefs = context.getSharedPreferences("companion", Context.MODE_PRIVATE)

    @Synchronized
    fun value(): String = prefs.getString(KEY, null) ?: renew()

    @Synchronized
    fun renew(): String {
        val bytes = ByteArray(32).also(SecureRandom()::nextBytes)
        val made = Base64.encodeToString(bytes, Base64.URL_SAFE or Base64.NO_PADDING or Base64.NO_WRAP)
        prefs.edit().putString(KEY, made).apply()
        return made
    }

    /** Takes equally long whatever is wrong with it. */
    fun matches(authorization: String?): Boolean =
        MessageDigest.isEqual("Bearer ${value()}".toByteArray(), authorization.orEmpty().toByteArray())

    private companion object {
        const val KEY = "token"
    }
}
