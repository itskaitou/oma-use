// SPDX-License-Identifier: MIT
package org.omause.companion

import java.io.BufferedInputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.URLDecoder
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.SynchronousQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit

class Request(val method: String, val path: String, val query: Map<String, String>, val headers: Map<String, String>, val body: String)

class Response(val status: Int, val body: ByteArray, val type: String = "application/json")

/** Just enough HTTP/1.1 for one computer: small requests, keep-alive, loopback only. */
class HttpServer(private val port: Int, private val answer: (Request) -> Response) {
    private val workers = ThreadPoolExecutor(0, MAX_CONNECTIONS, 30, TimeUnit.SECONDS, SynchronousQueue())
    private val acceptor = Executors.newSingleThreadExecutor()

    @Volatile
    private var socket: ServerSocket? = null

    fun start() {
        val open = ServerSocket(port, 8, InetAddress.getByName("127.0.0.1"))
        socket = open
        acceptor.execute {
            while (!open.isClosed) {
                val client = try {
                    open.accept()
                } catch (_: IOException) {
                    continue
                }
                try {
                    workers.execute { serve(client) }
                } catch (_: RejectedExecutionException) {
                    client.close()
                }
            }
        }
    }

    fun stop() {
        socket?.close()
        acceptor.shutdownNow()
        workers.shutdownNow()
    }

    private fun serve(client: Socket) = client.use {
        try {
            client.soTimeout = IDLE_MS
            client.tcpNoDelay = true
            val input = BufferedInputStream(client.getInputStream())
            val output = client.getOutputStream()
            while (socket?.isClosed == false) {
                val request = read(input) ?: break
                val response = try {
                    answer(request)
                } catch (e: ApiError) {
                    e.response()
                } catch (e: RuntimeException) {
                    ApiError(500, e.javaClass.simpleName).response()
                }
                write(output, response)
            }
        } catch (_: IOException) {
            // The computer went away, or sent something that is no request.
        }
    }

    private fun read(input: InputStream): Request? {
        val start = line(input)?.split(' ') ?: return null
        if (start.size != 3) throw IOException("no request")
        val headers = HashMap<String, String>()
        while (true) {
            val next = line(input) ?: throw IOException("cut off")
            if (next.isEmpty()) break
            if (headers.size >= MAX_HEADERS) throw IOException("too many headers")
            headers[next.substringBefore(':').trim().lowercase()] = next.substringAfter(':', "").trim()
        }
        val length = headers["content-length"]?.toIntOrNull() ?: 0
        if (length !in 0..MAX_BODY || "transfer-encoding" in headers) throw IOException("bad length")
        val body = ByteArray(length)
        var got = 0
        while (got < length) {
            val n = input.read(body, got, length - got)
            if (n < 0) throw IOException("cut off")
            got += n
        }
        val query = start[1].substringAfter('?', "").split('&').filter { '=' in it }
            .associate { it.substringBefore('=') to URLDecoder.decode(it.substringAfter('='), "UTF-8") }
        return Request(start[0], start[1].substringBefore('?'), query, headers, body.decodeToString())
    }

    private fun line(input: InputStream): String? {
        val out = StringBuilder()
        while (true) {
            when (val c = input.read()) {
                -1 -> return if (out.isEmpty()) null else throw IOException("cut off")
                '\n'.code -> return out.removeSuffix("\r").toString()
                else -> if (out.length < MAX_LINE) out.append(c.toChar()) else throw IOException("line too long")
            }
        }
    }

    private fun write(output: OutputStream, r: Response) {
        val head = "HTTP/1.1 ${r.status} ${if (r.status == 200) "OK" else "Error"}\r\nContent-Type: ${r.type}\r\n" +
            "Content-Length: ${r.body.size}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n\r\n"
        output.write(head.toByteArray() + r.body)
        output.flush()
    }

    private companion object {
        const val MAX_CONNECTIONS = 4
        const val MAX_HEADERS = 40
        const val MAX_LINE = 4096
        const val MAX_BODY = 64 * 1024
        const val IDLE_MS = 60_000
    }
}
