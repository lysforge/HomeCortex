package com.homecortex.tv.cast

import android.content.Context
import android.net.wifi.WifiManager
import android.util.Log
import com.homecortex.tv.HomeCortexApp
import com.homecortex.tv.data.ConfigStore
import fi.iki.elonen.NanoHTTPD
import java.net.DatagramPacket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.MulticastSocket
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Hardened UPnP / DLNA MediaRenderer:1 server for bug-free casting from Android & iOS apps
 * (Bilibili, Tencent Video, iQIYI, Youku, MangoTV, Douyin, Quark, Baidu Netdisk, VLC, etc.).
 *
 * Key compatibility fixes:
 * - Complete SCPD XML with full serviceStateTable (required by strict Chinese TV cast SDKs)
 * - Double-unescaping & CDATA extraction for signed query URLs (&amp; -> &)
 * - Deduplication when SetAVTransportURI is immediately followed by Play (< 3s)
 * - Accurate TRANSITIONING / PLAYING / PAUSED_PLAYBACK / STOPPED states & HH:MM:SS seekbar
 */
class DlnaRendererServer(
    private val context: Context,
    private val onCastPlay: (url: String, title: String) -> Unit,
    private val onCastPause: () -> Unit,
    private val onCastResume: () -> Unit,
    private val onCastStop: () -> Unit,
    private val onCastSeekSec: (Long) -> Unit,
    private val onCastVolume: (Int) -> Unit,
    private val onCastMute: (Boolean) -> Unit
) {
    private val running = AtomicBoolean(false)
    private var multicastLock: WifiManager.MulticastLock? = null
    private var ssdpThread: Thread? = null
    private var notifyThread: Thread? = null

    @Volatile
    private var currentUri: String = ""

    @Volatile
    private var currentMetadata: String = ""

    @Volatile
    private var currentTitle: String = "手机投屏"

    @Volatile
    private var lastLaunchedUri: String = ""

    @Volatile
    private var lastLaunchedAtMs: Long = 0L

    private val udn: String by lazy {
        val id = HomeCortexApp.instance.configStore.load().deviceId
        "uuid:" + UUID.nameUUIDFromBytes("homecortex-dlna-$id".toByteArray()).toString()
    }

    fun start() {
        if (!running.compareAndSet(false, true)) return
        try {
            val wm = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
            multicastLock = wm?.createMulticastLock("HomeCortexDLNA")?.apply {
                setReferenceCounted(true)
                acquire()
            }
        } catch (_: Exception) {
        }

        ssdpThread = Thread({ runSsdpLoop() }, "HomeCortex-SSDP").apply {
            isDaemon = true
            start()
        }
        notifyThread = Thread({ runNotifyLoop() }, "HomeCortex-SSDP-Notify").apply {
            isDaemon = true
            start()
        }
        Log.i("DlnaRenderer", "Hardened DLNA MediaRenderer started udn=$udn")
    }

    fun stop() {
        running.set(false)
        ssdpThread?.interrupt()
        notifyThread?.interrupt()
        try {
            multicastLock?.takeIf { it.isHeld }?.release()
        } catch (_: Exception) {
        }
    }

    private fun locationUrl(): String {
        val ip = ConfigStore.getLocalIpAddress()
        val port = HomeCortexApp.instance.configStore.load().webPort
        return "http://$ip:$port/dlna/description.xml"
    }

    private fun runSsdpLoop() {
        var sock: MulticastSocket? = null
        try {
            val group = InetAddress.getByName("239.255.255.250")
            sock = MulticastSocket(null).apply {
                reuseAddress = true
                bind(InetSocketAddress(1900))
                joinGroup(group)
                soTimeout = 3000
            }
            val buf = ByteArray(4096)
            while (running.get()) {
                try {
                    val pkt = DatagramPacket(buf, buf.size)
                    sock.receive(pkt)
                    if (!HomeCortexApp.instance.configStore.load().dlnaEnabled) continue
                    val msg = String(pkt.data, 0, pkt.length, Charsets.UTF_8)
                    if (msg.startsWith("M-SEARCH", ignoreCase = true)) {
                        handleMSearch(sock, pkt.address, pkt.port, msg)
                    }
                } catch (_: java.net.SocketTimeoutException) {
                }
            }
        } catch (e: Exception) {
            Log.w("DlnaRenderer", "SSDP loop error: ${e.message}")
        } finally {
            try {
                sock?.close()
            } catch (_: Exception) {
            }
        }
    }

    private fun handleMSearch(sock: MulticastSocket, addr: InetAddress, port: Int, msg: String) {
        val stLine = msg.lineSequence().firstOrNull { it.trim().startsWith("ST:", ignoreCase = true) } ?: return
        val st = stLine.substringAfter(':').trim()
        val targets = when {
            st.equals("ssdp:all", true) -> listOf(
                "upnp:rootdevice",
                udn,
                "urn:schemas-upnp-org:device:MediaRenderer:1",
                "urn:schemas-upnp-org:service:AVTransport:1",
                "urn:schemas-upnp-org:service:RenderingControl:1",
                "urn:schemas-upnp-org:service:ConnectionManager:1"
            )
            st.equals("upnp:rootdevice", true) ||
                st.equals("urn:schemas-upnp-org:device:MediaRenderer:1", true) ||
                st.equals("urn:schemas-upnp-org:service:AVTransport:1", true) ||
                st.equals("urn:schemas-upnp-org:service:RenderingControl:1", true) ||
                st.equals("urn:schemas-upnp-org:service:ConnectionManager:1", true) ||
                st.equals(udn, true) -> listOf(st)
            else -> return
        }
        val loc = locationUrl()
        for (t in targets) {
            val usn = if (t == udn) udn else "$udn::$t"
            val resp = buildString {
                append("HTTP/1.1 200 OK\r\n")
                append("CACHE-CONTROL: max-age=1800\r\n")
                append("EXT:\r\n")
                append("LOCATION: ").append(loc).append("\r\n")
                append("SERVER: Linux/3.10 UPnP/1.0 HomeCortexTV/2.0\r\n")
                append("ST: ").append(t).append("\r\n")
                append("USN: ").append(usn).append("\r\n\r\n")
            }.toByteArray(Charsets.UTF_8)
            try {
                sock.send(DatagramPacket(resp, resp.size, addr, port))
            } catch (_: Exception) {
            }
        }
    }

    private fun runNotifyLoop() {
        val group = InetAddress.getByName("239.255.255.250")
        val nts = listOf(
            "upnp:rootdevice",
            udn,
            "urn:schemas-upnp-org:device:MediaRenderer:1",
            "urn:schemas-upnp-org:service:AVTransport:1",
            "urn:schemas-upnp-org:service:RenderingControl:1",
            "urn:schemas-upnp-org:service:ConnectionManager:1"
        )
        while (running.get()) {
            if (HomeCortexApp.instance.configStore.load().dlnaEnabled) {
                try {
                    val sock = MulticastSocket()
                    sock.timeToLive = 4
                    val loc = locationUrl()
                    for (nt in nts) {
                        val usn = if (nt == udn) udn else "$udn::$nt"
                        val pktStr = buildString {
                            append("NOTIFY * HTTP/1.1\r\n")
                            append("HOST: 239.255.255.250:1900\r\n")
                            append("CACHE-CONTROL: max-age=1800\r\n")
                            append("LOCATION: ").append(loc).append("\r\n")
                            append("NT: ").append(nt).append("\r\n")
                            append("NTS: ssdp:alive\r\n")
                            append("SERVER: Linux/3.10 UPnP/1.0 HomeCortexTV/2.0\r\n")
                            append("USN: ").append(usn).append("\r\n\r\n")
                        }
                        val bytes = pktStr.toByteArray(Charsets.UTF_8)
                        sock.send(DatagramPacket(bytes, bytes.size, group, 1900))
                    }
                    sock.close()
                } catch (_: Exception) {
                }
            }
            try {
                Thread.sleep(18_000)
            } catch (_: InterruptedException) {
                break
            }
        }
    }

    fun handleHttp(session: NanoHTTPD.IHTTPSession, bodyText: String): NanoHTTPD.Response {
        val uri = session.uri
        return when (uri) {
            "/dlna/description.xml" -> xmlResponse(buildDescriptionXml())
            "/dlna/avtransport_scpd.xml" -> xmlResponse(AVTRANSPORT_SCPD)
            "/dlna/renderingcontrol_scpd.xml" -> xmlResponse(RENDERINGCONTROL_SCPD)
            "/dlna/connectionmanager_scpd.xml" -> xmlResponse(CONNECTIONMANAGER_SCPD)
            "/dlna/avtransport_control" -> handleAvTransportSoap(session.headers["soapaction"] ?: "", bodyText)
            "/dlna/renderingcontrol_control" -> handleRenderingSoap(session.headers["soapaction"] ?: "", bodyText)
            "/dlna/connectionmanager_control" -> handleConnMgrSoap(session.headers["soapaction"] ?: "")
            "/dlna/event" -> NanoHTTPD.newFixedLengthResponse(NanoHTTPD.Response.Status.OK, "text/plain", "").apply {
                addHeader("SID", "uuid:${UUID.randomUUID()}")
                addHeader("TIMEOUT", "Second-1800")
            }
            else -> NanoHTTPD.newFixedLengthResponse(NanoHTTPD.Response.Status.NOT_FOUND, "text/plain", "Not found")
        }
    }

    private fun triggerCastPlay(mediaUrl: String, title: String) {
        val now = System.currentTimeMillis()
        // Deduplicate SetAVTransportURI immediately followed by Play from Chinese video apps
        if (mediaUrl == lastLaunchedUri && (now - lastLaunchedAtMs) < 3500L) {
            return
        }
        lastLaunchedUri = mediaUrl
        lastLaunchedAtMs = now
        onCastPlay(mediaUrl, title)
    }

    private fun handleAvTransportSoap(soapAction: String, body: String): NanoHTTPD.Response {
        val action = soapAction.substringAfter('#').trim('"', ' ')
        val st = HomeCortexApp.instance.playbackState
        return when (action) {
            "SetAVTransportURI", "SetNextAVTransportURI" -> {
                val rawUrl = extractXmlTag(body, "CurrentURI").ifBlank { extractXmlTag(body, "NextURI") }
                val mediaUrl = deepUnescapeXml(rawUrl).trim()
                val metaRaw = extractXmlTag(body, "CurrentURIMetaData").ifBlank { extractXmlTag(body, "NextURIMetaData") }
                val meta = deepUnescapeXml(metaRaw)
                val parsedTitle = deepUnescapeXml(extractXmlTag(meta, "dc:title").ifBlank { extractXmlTag(meta, "title") })
                    .trim()
                    .ifBlank { "手机投屏" }
                if (mediaUrl.isNotBlank()) {
                    currentUri = mediaUrl
                    currentMetadata = meta
                    currentTitle = parsedTitle
                    if (action == "SetAVTransportURI") {
                        triggerCastPlay(mediaUrl, parsedTitle)
                    }
                }
                soapOk("urn:schemas-upnp-org:service:AVTransport:1", action, "")
            }
            "Play" -> {
                val now = System.currentTimeMillis()
                val recentlyLaunched = currentUri == lastLaunchedUri && (now - lastLaunchedAtMs) < 3500L
                when {
                    recentlyLaunched -> Unit // Already starting from SetAVTransportURI
                    st.mode == "cast" && !st.playing -> onCastResume()
                    currentUri.isNotBlank() && st.url != currentUri -> triggerCastPlay(currentUri, currentTitle)
                }
                soapOk("urn:schemas-upnp-org:service:AVTransport:1", "Play", "")
            }
            "Pause" -> {
                onCastPause()
                soapOk("urn:schemas-upnp-org:service:AVTransport:1", "Pause", "")
            }
            "Stop" -> {
                lastLaunchedUri = ""
                onCastStop()
                soapOk("urn:schemas-upnp-org:service:AVTransport:1", "Stop", "")
            }
            "Seek" -> {
                val target = extractXmlTag(body, "Target")
                val sec = parseHmsToSec(target)
                if (sec >= 0) onCastSeekSec(sec)
                soapOk("urn:schemas-upnp-org:service:AVTransport:1", "Seek", "")
            }
            "GetTransportInfo" -> {
                val recentlyLaunched = (System.currentTimeMillis() - lastLaunchedAtMs) < 2500L
                val stateStr = when {
                    st.playing -> "PLAYING"
                    recentlyLaunched -> "TRANSITIONING"
                    st.mode == "cast" && st.url.isNotBlank() -> "PAUSED_PLAYBACK"
                    else -> "STOPPED"
                }
                soapOk(
                    "urn:schemas-upnp-org:service:AVTransport:1",
                    "GetTransportInfo",
                    "<CurrentTransportState>$stateStr</CurrentTransportState><CurrentTransportStatus>OK</CurrentTransportStatus><CurrentSpeed>1</CurrentSpeed>"
                )
            }
            "GetPositionInfo" -> {
                val dur = formatSecToHms(st.durationSec)
                val pos = formatSecToHms(st.positionSec)
                soapOk(
                    "urn:schemas-upnp-org:service:AVTransport:1",
                    "GetPositionInfo",
                    "<Track>1</Track><TrackDuration>$dur</TrackDuration><TrackMetaData>${escapeXml(currentMetadata)}</TrackMetaData>" +
                        "<TrackURI>${escapeXml(currentUri)}</TrackURI><RelTime>$pos</RelTime><AbsTime>$pos</AbsTime>" +
                        "<RelCount>2147483647</RelCount><AbsCount>2147483647</AbsCount>"
                )
            }
            "GetMediaInfo" -> {
                val dur = formatSecToHms(st.durationSec)
                soapOk(
                    "urn:schemas-upnp-org:service:AVTransport:1",
                    "GetMediaInfo",
                    "<NrTracks>1</NrTracks><MediaDuration>$dur</MediaDuration><CurrentURI>${escapeXml(currentUri)}</CurrentURI>" +
                        "<CurrentURIMetaData>${escapeXml(currentMetadata)}</CurrentURIMetaData><NextURI></NextURI><NextURIMetaData></NextURIMetaData>" +
                        "<PlayMedium>NETWORK</PlayMedium><RecordMedium>NOT_IMPLEMENTED</RecordMedium><WriteStatus>NOT_IMPLEMENTED</WriteStatus>"
                )
            }
            "GetCurrentTransportActions" -> soapOk(
                "urn:schemas-upnp-org:service:AVTransport:1",
                "GetCurrentTransportActions",
                "<Actions>Play,Stop,Pause,Seek</Actions>"
            )
            "GetDeviceCapabilities" -> soapOk(
                "urn:schemas-upnp-org:service:AVTransport:1",
                "GetDeviceCapabilities",
                "<PlayMedia>NETWORK</PlayMedia><RecMedia>NOT_IMPLEMENTED</RecMedia><RecQualityModes>NOT_IMPLEMENTED</RecQualityModes>"
            )
            else -> soapOk("urn:schemas-upnp-org:service:AVTransport:1", action.ifBlank { "Action" }, "")
        }
    }

    private fun handleRenderingSoap(soapAction: String, body: String): NanoHTTPD.Response {
        val action = soapAction.substringAfter('#').trim('"', ' ')
        val st = HomeCortexApp.instance.playbackState
        return when (action) {
            "GetVolume" -> soapOk(
                "urn:schemas-upnp-org:service:RenderingControl:1",
                "GetVolume",
                "<CurrentVolume>${st.volume}</CurrentVolume>"
            )
            "SetVolume" -> {
                val v = extractXmlTag(body, "DesiredVolume").toIntOrNull()
                if (v != null) onCastVolume(v.coerceIn(0, 100))
                soapOk("urn:schemas-upnp-org:service:RenderingControl:1", "SetVolume", "")
            }
            "GetMute" -> soapOk(
                "urn:schemas-upnp-org:service:RenderingControl:1",
                "GetMute",
                "<CurrentMute>${if (st.volume == 0) 1 else 0}</CurrentMute>"
            )
            "SetMute" -> {
                val m = extractXmlTag(body, "DesiredMute")
                onCastMute(m == "1" || m.equals("true", true))
                soapOk("urn:schemas-upnp-org:service:RenderingControl:1", "SetMute", "")
            }
            else -> soapOk("urn:schemas-upnp-org:service:RenderingControl:1", action.ifBlank { "Action" }, "")
        }
    }

    private fun handleConnMgrSoap(soapAction: String): NanoHTTPD.Response {
        val action = soapAction.substringAfter('#').trim('"', ' ')
        return when (action) {
            "GetProtocolInfo" -> soapOk(
                "urn:schemas-upnp-org:service:ConnectionManager:1",
                "GetProtocolInfo",
                "<Source></Source><Sink>http-get:*:video/mp4:*,http-get:*:video/x-mkv:*,http-get:*:video/x-flv:*,http-get:*:application/vnd.apple.mpegurl:*,http-get:*:application/x-mpegurl:*,http-get:*:video/MP2T:*,http-get:*:audio/mpeg:*,http-get:*:audio/aac:*,http-get:*:*:*</Sink>"
            )
            "GetCurrentConnectionIDs" -> soapOk(
                "urn:schemas-upnp-org:service:ConnectionManager:1",
                "GetCurrentConnectionIDs",
                "<ConnectionIDs>0</ConnectionIDs>"
            )
            "GetCurrentConnectionInfo" -> soapOk(
                "urn:schemas-upnp-org:service:ConnectionManager:1",
                "GetCurrentConnectionInfo",
                "<RcsID>0</RcsID><AVTransportID>0</AVTransportID><ProtocolInfo>http-get:*:*:*</ProtocolInfo><PeerConnectionManager></PeerConnectionManager><PeerConnectionID>-1</PeerConnectionID><Direction>Input</Direction><Status>OK</Status>"
            )
            else -> soapOk("urn:schemas-upnp-org:service:ConnectionManager:1", action.ifBlank { "Action" }, "")
        }
    }

    private fun soapOk(serviceType: String, action: String, innerXml: String): NanoHTTPD.Response {
        val xml = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:${action}Response xmlns:u="$serviceType">$innerXml</u:${action}Response>
  </s:Body>
</s:Envelope>"""
        return xmlResponse(xml)
    }

    private fun xmlResponse(xml: String): NanoHTTPD.Response =
        NanoHTTPD.newFixedLengthResponse(NanoHTTPD.Response.Status.OK, "text/xml; charset=utf-8", xml)

    private fun buildDescriptionXml(): String {
        val cfg = HomeCortexApp.instance.configStore.load()
        val ip = ConfigStore.getLocalIpAddress()
        val base = "http://$ip:${cfg.webPort}"
        return """<?xml version="1.0" encoding="utf-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <URLBase>$base</URLBase>
  <device>
    <deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>
    <friendlyName>${escapeXml(cfg.dlnaName)}</friendlyName>
    <manufacturer>HomeCortex</manufacturer>
    <modelName>HomeCortex TV</modelName>
    <modelDescription>Smart TV Media Renderer</modelDescription>
    <modelNumber>2.0</modelNumber>
    <UDN>$udn</UDN>
    <dlna:X_DLNADOC>DMR-1.50</dlna:X_DLNADOC>
    <serviceList>
      <service>
        <serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
        <serviceId>urn:upnp-org:serviceId:AVTransport</serviceId>
        <SCPDURL>/dlna/avtransport_scpd.xml</SCPDURL>
        <controlURL>/dlna/avtransport_control</controlURL>
        <eventSubURL>/dlna/event</eventSubURL>
      </service>
      <service>
        <serviceType>urn:schemas-upnp-org:service:RenderingControl:1</serviceType>
        <serviceId>urn:upnp-org:serviceId:RenderingControl</serviceId>
        <SCPDURL>/dlna/renderingcontrol_scpd.xml</SCPDURL>
        <controlURL>/dlna/renderingcontrol_control</controlURL>
        <eventSubURL>/dlna/event</eventSubURL>
      </service>
      <service>
        <serviceType>urn:schemas-upnp-org:service:ConnectionManager:1</serviceType>
        <serviceId>urn:upnp-org:serviceId:ConnectionManager</serviceId>
        <SCPDURL>/dlna/connectionmanager_scpd.xml</SCPDURL>
        <controlURL>/dlna/connectionmanager_control</controlURL>
        <eventSubURL>/dlna/event</eventSubURL>
      </service>
    </serviceList>
  </device>
</root>"""
    }

    private fun extractXmlTag(xml: String, tag: String): String {
        val escaped = Regex.escape(tag)
        val r = Regex("""<[^>/\s]*?$escaped(?:\s[^>]*)?>(.*?)</[^>/\s]*?$escaped>""", setOf(RegexOption.IGNORE_CASE, RegexOption.DOT_MATCHES_ALL))
        val raw = r.find(xml)?.groupValues?.getOrNull(1)?.trim() ?: ""
        return if (raw.startsWith("<![CDATA[") && raw.endsWith("]]>")) {
            raw.removePrefix("<![CDATA[").removeSuffix("]]>")
        } else {
            raw
        }
    }

    private fun escapeXml(s: String): String = s
        .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace("\"", "&quot;").replace("'", "&apos;")

    private fun deepUnescapeXml(s: String): String {
        var cur = s
        repeat(2) {
            cur = cur.replace("&lt;", "<").replace("&gt;", ">")
                .replace("&quot;", "\"").replace("&apos;", "'").replace("&amp;", "&")
        }
        return cur
    }

    private fun formatSecToHms(sec: Long): String {
        val s = sec.coerceAtLeast(0)
        val h = s / 3600
        val m = (s % 3600) / 60
        val r = s % 60
        return String.format("%02d:%02d:%02d", h, m, r)
    }

    private fun parseHmsToSec(hms: String): Long {
        val parts = hms.trim().split(':')
        if (parts.size != 3) return -1
        val h = parts[0].toLongOrNull() ?: return -1
        val m = parts[1].toLongOrNull() ?: return -1
        val s = parts[2].substringBefore('.').toLongOrNull() ?: return -1
        return h * 3600 + m * 60 + s
    }

    companion object {
        private const val AVTRANSPORT_SCPD = """<?xml version="1.0" encoding="utf-8"?>
<scpd xmlns="urn:schemas-upnp-org:service-1-0"><specVersion><major>1</major><minor>0</minor></specVersion>
<actionList>
  <action><name>SetAVTransportURI</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>CurrentURI</name><direction>in</direction><relatedStateVariable>AVTransportURI</relatedStateVariable></argument><argument><name>CurrentURIMetaData</name><direction>in</direction><relatedStateVariable>AVTransportURIMetaData</relatedStateVariable></argument></argumentList></action>
  <action><name>SetNextAVTransportURI</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>NextURI</name><direction>in</direction><relatedStateVariable>AVTransportURI</relatedStateVariable></argument><argument><name>NextURIMetaData</name><direction>in</direction><relatedStateVariable>AVTransportURIMetaData</relatedStateVariable></argument></argumentList></action>
  <action><name>Play</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>Speed</name><direction>in</direction><relatedStateVariable>TransportPlaySpeed</relatedStateVariable></argument></argumentList></action>
  <action><name>Pause</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument></argumentList></action>
  <action><name>Stop</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument></argumentList></action>
  <action><name>Seek</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>Unit</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_SeekMode</relatedStateVariable></argument><argument><name>Target</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_SeekTarget</relatedStateVariable></argument></argumentList></action>
  <action><name>GetTransportInfo</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>CurrentTransportState</name><direction>out</direction><relatedStateVariable>TransportState</relatedStateVariable></argument><argument><name>CurrentTransportStatus</name><direction>out</direction><relatedStateVariable>TransportStatus</relatedStateVariable></argument><argument><name>CurrentSpeed</name><direction>out</direction><relatedStateVariable>TransportPlaySpeed</relatedStateVariable></argument></argumentList></action>
  <action><name>GetPositionInfo</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>Track</name><direction>out</direction><relatedStateVariable>CurrentTrack</relatedStateVariable></argument><argument><name>TrackDuration</name><direction>out</direction><relatedStateVariable>CurrentTrackDuration</relatedStateVariable></argument><argument><name>TrackMetaData</name><direction>out</direction><relatedStateVariable>CurrentTrackMetaData</relatedStateVariable></argument><argument><name>TrackURI</name><direction>out</direction><relatedStateVariable>CurrentTrackURI</relatedStateVariable></argument><argument><name>RelTime</name><direction>out</direction><relatedStateVariable>RelativeTimePosition</relatedStateVariable></argument><argument><name>AbsTime</name><direction>out</direction><relatedStateVariable>AbsoluteTimePosition</relatedStateVariable></argument><argument><name>RelCount</name><direction>out</direction><relatedStateVariable>RelativeCounterPosition</relatedStateVariable></argument><argument><name>AbsCount</name><direction>out</direction><relatedStateVariable>AbsoluteCounterPosition</relatedStateVariable></argument></argumentList></action>
  <action><name>GetMediaInfo</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>NrTracks</name><direction>out</direction><relatedStateVariable>NumberOfTracks</relatedStateVariable></argument><argument><name>MediaDuration</name><direction>out</direction><relatedStateVariable>CurrentMediaDuration</relatedStateVariable></argument><argument><name>CurrentURI</name><direction>out</direction><relatedStateVariable>AVTransportURI</relatedStateVariable></argument><argument><name>CurrentURIMetaData</name><direction>out</direction><relatedStateVariable>AVTransportURIMetaData</relatedStateVariable></argument><argument><name>NextURI</name><direction>out</direction><relatedStateVariable>NextAVTransportURI</relatedStateVariable></argument><argument><name>NextURIMetaData</name><direction>out</direction><relatedStateVariable>NextAVTransportURIMetaData</relatedStateVariable></argument><argument><name>PlayMedium</name><direction>out</direction><relatedStateVariable>PlaybackStorageMedium</relatedStateVariable></argument><argument><name>RecordMedium</name><direction>out</direction><relatedStateVariable>RecordStorageMedium</relatedStateVariable></argument><argument><name>WriteStatus</name><direction>out</direction><relatedStateVariable>RecordMediumWriteStatus</relatedStateVariable></argument></argumentList></action>
  <action><name>GetCurrentTransportActions</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>Actions</name><direction>out</direction><relatedStateVariable>CurrentTransportActions</relatedStateVariable></argument></argumentList></action>
</actionList>
<serviceStateTable>
  <stateVariable sendEvents="yes"><name>LastChange</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>TransportState</name><dataType>string</dataType><allowedValueList><allowedValue>STOPPED</allowedValue><allowedValue>PLAYING</allowedValue><allowedValue>PAUSED_PLAYBACK</allowedValue><allowedValue>TRANSITIONING</allowedValue></allowedValueList></stateVariable>
  <stateVariable sendEvents="no"><name>TransportStatus</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>TransportPlaySpeed</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>AVTransportURI</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>AVTransportURIMetaData</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>NextAVTransportURI</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>NextAVTransportURIMetaData</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>CurrentTrack</name><dataType>ui4</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>CurrentTrackDuration</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>CurrentTrackMetaData</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>CurrentTrackURI</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>RelativeTimePosition</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>AbsoluteTimePosition</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>RelativeCounterPosition</name><dataType>i4</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>AbsoluteCounterPosition</name><dataType>i4</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>NumberOfTracks</name><dataType>ui4</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>CurrentMediaDuration</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>PlaybackStorageMedium</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>RecordStorageMedium</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>RecordMediumWriteStatus</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>CurrentTransportActions</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>A_ARG_TYPE_InstanceID</name><dataType>ui4</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>A_ARG_TYPE_SeekMode</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>A_ARG_TYPE_SeekTarget</name><dataType>string</dataType></stateVariable>
</serviceStateTable></scpd>"""

        private const val RENDERINGCONTROL_SCPD = """<?xml version="1.0" encoding="utf-8"?>
<scpd xmlns="urn:schemas-upnp-org:service-1-0"><specVersion><major>1</major><minor>0</minor></specVersion>
<actionList>
  <action><name>GetVolume</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>Channel</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Channel</relatedStateVariable></argument><argument><name>CurrentVolume</name><direction>out</direction><relatedStateVariable>Volume</relatedStateVariable></argument></argumentList></action>
  <action><name>SetVolume</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>Channel</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Channel</relatedStateVariable></argument><argument><name>DesiredVolume</name><direction>in</direction><relatedStateVariable>Volume</relatedStateVariable></argument></argumentList></action>
  <action><name>GetMute</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>Channel</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Channel</relatedStateVariable></argument><argument><name>CurrentMute</name><direction>out</direction><relatedStateVariable>Mute</relatedStateVariable></argument></argumentList></action>
  <action><name>SetMute</name><argumentList><argument><name>InstanceID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_InstanceID</relatedStateVariable></argument><argument><name>Channel</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Channel</relatedStateVariable></argument><argument><name>DesiredMute</name><direction>in</direction><relatedStateVariable>Mute</relatedStateVariable></argument></argumentList></action>
</actionList>
<serviceStateTable>
  <stateVariable sendEvents="yes"><name>LastChange</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>Volume</name><dataType>ui2</dataType><allowedValueRange><minimum>0</minimum><maximum>100</maximum><step>1</step></allowedValueRange></stateVariable>
  <stateVariable sendEvents="no"><name>Mute</name><dataType>boolean</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>A_ARG_TYPE_InstanceID</name><dataType>ui4</dataType></stateVariable>
  <stateVariable sendEvents="no"><name>A_ARG_TYPE_Channel</name><dataType>string</dataType></stateVariable>
</serviceStateTable></scpd>"""

        private const val CONNECTIONMANAGER_SCPD = """<?xml version="1.0" encoding="utf-8"?>
<scpd xmlns="urn:schemas-upnp-org:service-1-0"><specVersion><major>1</major><minor>0</minor></specVersion>
<actionList>
  <action><name>GetProtocolInfo</name><argumentList><argument><name>Source</name><direction>out</direction><relatedStateVariable>SourceProtocolInfo</relatedStateVariable></argument><argument><name>Sink</name><direction>out</direction><relatedStateVariable>SinkProtocolInfo</relatedStateVariable></argument></argumentList></action>
  <action><name>GetCurrentConnectionIDs</name><argumentList><argument><name>ConnectionIDs</name><direction>out</direction><relatedStateVariable>CurrentConnectionIDs</relatedStateVariable></argument></argumentList></action>
</actionList>
<serviceStateTable>
  <stateVariable sendEvents="yes"><name>SourceProtocolInfo</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="yes"><name>SinkProtocolInfo</name><dataType>string</dataType></stateVariable>
  <stateVariable sendEvents="yes"><name>CurrentConnectionIDs</name><dataType>string</dataType></stateVariable>
</serviceStateTable></scpd>"""
    }
}
