package com.elink.client

import android.app.Activity
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import androidx.core.content.pm.PackageInfoCompat
import java.io.ByteArrayOutputStream
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import java.util.zip.ZipFile
import kotlinx.coroutines.*
import kotlinx.serialization.json.*

internal data class AndroidUpdate(val version: String, val notes: String, val apkUrl: String,
    val sha256: String, val size: Long, val code: Long, val certificate: String)

internal object UpdateClient {
    private const val API = "https://api.github.com/repos/yuyuyu501/elink/releases/latest"
    private const val ORIGIN = "https://github.com/yuyuyu501/elink/releases/download"
    private const val MAX_APK_BYTES = 256L * 1024 * 1024
    private val digestPattern = Regex("[0-9a-f]{64}")
    private val versionPattern = Regex("[0-9]{1,9}\\.[0-9]{1,9}\\.[0-9]{1,9}")

    fun newer(candidate: String, current: String): Boolean {
        fun parts(value: String) = value.removePrefix("v").takeIf { versionPattern.matches(it) }
            ?.split('.')?.map(String::toInt)
        val a = parts(candidate) ?: return false
        val b = parts(current) ?: return false
        return a.indices.firstOrNull { a[it] != b[it] }?.let { a[it] > b[it] } ?: false
    }

    internal fun asset(release: JsonObject, version: String, name: String): JsonObject {
        val entry = release.getValue("assets").jsonArray.singleOrNull { it.jsonObject["name"] == JsonPrimitive(name) }
            ?.jsonObject ?: error("该版本没有唯一匹配的 $name")
        require(entry["browser_download_url"] == JsonPrimitive("$ORIGIN/v$version/$name") &&
            entry["state"] == JsonPrimitive("uploaded")) { "更新附件来源无效" }
        return entry
    }

    internal fun parse(release: JsonObject, version: String, verification: JsonObject, sums: String,
                       currentCode: Long, supported: List<String>): AndroidUpdate {
        require(versionPattern.matches(version) && verification["version"] == JsonPrimitive(version))
        val report = verification.getValue("platforms").jsonObject.getValue("android").jsonObject
        require(report["platform"] == JsonPrimitive("android-universal") && report["signed"] == JsonPrimitive(true) &&
            report["application_id"] == JsonPrimitive("com.elink.client") && report["version"] == JsonPrimitive(version))
        require(report.getValue("abis").jsonArray.any { it.jsonPrimitive.content in supported }) { "没有匹配本机架构的 APK" }
        val code = report.getValue("version_code").jsonPrimitive.long
        require(code > currentCode) { "安装包版本未递增" }
        val certificate = report.getValue("certificate_sha256").jsonPrimitive.content
        require(digestPattern.matches(certificate))
        val name = "Elink-$version-android-universal.apk"
        val apk = asset(release, version, name)
        val size = apk.getValue("size").jsonPrimitive.long
        require(size in 1..MAX_APK_BYTES)
        val recorded = report.getValue("apk").jsonObject
        val sha = recorded.getValue("sha256").jsonPrimitive.content
        require(recorded["name"] == JsonPrimitive(name) && recorded["size"] == JsonPrimitive(size) &&
            digestPattern.matches(sha) && apk["digest"] == JsonPrimitive("sha256:$sha") &&
            sums.lineSequence().singleOrNull { it.endsWith("  $name") } == "$sha  $name") { "安装包摘要不一致" }
        return AndroidUpdate(version, release["body"]?.jsonPrimitive?.content.orEmpty(),
            apk.getValue("browser_download_url").jsonPrimitive.content, sha, size, code, certificate)
    }

    suspend fun check(activity: Activity): AndroidUpdate? = withContext(Dispatchers.IO) {
        val current = activity.packageManager.getPackageInfo(activity.packageName, 0)
        val release = Json.parseToJsonElement(request(API)).jsonObject
        val tag = release.getValue("tag_name").jsonPrimitive.content
        require(tag.startsWith("v") && versionPattern.matches(tag.drop(1)) &&
            release["draft"] == JsonPrimitive(false) && release["prerelease"] == JsonPrimitive(false))
        val version = tag.drop(1)
        if (!newer(version, current.versionName.orEmpty())) return@withContext null
        fun metadata(name: String) = request(asset(release, version, name).getValue("browser_download_url").jsonPrimitive.content)
        parse(release, version, Json.parseToJsonElement(metadata("verification.json")).jsonObject,
            metadata("SHA256SUMS.txt"), PackageInfoCompat.getLongVersionCode(current), Build.SUPPORTED_ABIS.toList())
    }

    suspend fun downloadAndInstall(
        activity: Activity, update: AndroidUpdate, onProgress: (Int) -> Unit
    ) = withContext(Dispatchers.IO) {
        if (!activity.packageManager.canRequestPackageInstalls()) {
            withContext(Dispatchers.Main) {
                activity.startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${activity.packageName}")))
            }
            error("请允许 Elink 安装更新，再返回检查更新")
        }
        val directory = File(activity.cacheDir, "updates").apply { mkdirs() }
        val temporary = File.createTempFile("incoming-", ".apk", directory)
        val apk = File(directory, "${update.sha256}.apk")
        try {
            val digest = MessageDigest.getInstance("SHA-256")
            val connection = connect(update.apkUrl)
            try {
                require(connection.responseCode == 200 && connection.url.protocol == "https") { "下载失败" }
                connection.inputStream.use { input -> temporary.outputStream().use { output ->
                    val buffer = ByteArray(64 * 1024)
                    var total = 0L
                    var lastPercent = 0
                    while (true) {
                        ensureActive()
                        val count = input.read(buffer)
                        if (count < 0) break
                        total += count
                        require(total <= update.size) { "更新文件超过大小限制" }
                        digest.update(buffer, 0, count)
                        output.write(buffer, 0, count)
                        val percent = (total * 100 / update.size).toInt()
                        if (percent != lastPercent) {
                            lastPercent = percent
                            withContext(Dispatchers.Main) { onProgress(percent) }
                        }
                    }
                    require(total == update.size && digest.digest().hex() == update.sha256) { "更新文件校验失败" }
                } }
            } finally { connection.disconnect() }
            ensureActive()
            verify(activity, temporary, update)
            check(temporary.renameTo(apk)) { "无法保存更新安装包" }
            withContext(Dispatchers.Main) {
                ensureActive()
                val uri = FileProvider.getUriForFile(activity, "${activity.packageName}.updates", apk)
                activity.startActivity(Intent(Intent.ACTION_VIEW).apply {
                    setDataAndType(uri, "application/vnd.android.package-archive")
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                })
            }
        } finally { temporary.delete() }
    }

    private fun ByteArray.hex() = joinToString("") { "%02x".format(it) }

    @Suppress("DEPRECATION")
    private fun verify(activity: Activity, apk: File, update: AndroidUpdate) {
        val flags = if (Build.VERSION.SDK_INT >= 28) PackageManager.GET_SIGNING_CERTIFICATES else PackageManager.GET_SIGNATURES
        val pm = activity.packageManager
        val installed = pm.getPackageInfo(activity.packageName, flags)
        val archive = pm.getPackageArchiveInfo(apk.absolutePath, flags) ?: error("无效 Android 安装包")
        require(archive.packageName == installed.packageName && archive.versionName == update.version &&
            PackageInfoCompat.getLongVersionCode(archive) == update.code && update.code > PackageInfoCompat.getLongVersionCode(installed))
        fun fingerprints(info: PackageInfo): Set<String> {
            val signers = if (Build.VERSION.SDK_INT >= 28) info.signingInfo?.apkContentsSigners else info.signatures
            return signers.orEmpty().map { MessageDigest.getInstance("SHA-256").digest(it.toByteArray()).hex() }.toSet()
        }
        require(fingerprints(installed) == setOf(update.certificate) && fingerprints(archive) == fingerprints(installed)) {
            "签名不一致，已停止安装。调试版不能直接覆盖为正式版。"
        }
        ZipFile(apk).use { zip -> require(Build.SUPPORTED_ABIS.any { zip.getEntry("lib/$it/libjingle_peerconnection_so.so") != null }) }
    }

    private fun connect(address: String) = (URL(address).openConnection() as HttpURLConnection).apply {
        connectTimeout = 12000
        readTimeout = 20000
        setRequestProperty("User-Agent", "Elink-Android")
    }
    private fun request(address: String): String {
        val connection = connect(address)
        try {
            require(connection.responseCode == 200 && connection.url.protocol == "https") { "检查更新失败：HTTP ${connection.responseCode}" }
            return connection.inputStream.use { input ->
                val out = ByteArrayOutputStream()
                val buffer = ByteArray(8192)
                while (true) {
                    val count = input.read(buffer)
                    if (count < 0) break
                    require(out.size() + count <= 1024 * 1024) { "更新信息过大" }
                    out.write(buffer, 0, count)
                }
                out.toString("UTF-8")
            }
        } finally { connection.disconnect() }
    }
}
