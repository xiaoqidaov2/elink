plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
}

val androidKeystore = System.getenv("ELINK_ANDROID_KEYSTORE")
val androidStorePassword = System.getenv("ELINK_ANDROID_STORE_PASSWORD")
val androidKeyAlias = System.getenv("ELINK_ANDROID_KEY_ALIAS")
val androidKeyPassword = System.getenv("ELINK_ANDROID_KEY_PASSWORD")
val hasAndroidSigning = listOf(
    androidKeystore, androidStorePassword, androidKeyAlias, androidKeyPassword
).all { !it.isNullOrBlank() }

android {
    namespace = "com.elink.client"
    compileSdk = 35
    defaultConfig {
        applicationId = "com.elink.client"
        minSdk = 26
        targetSdk = 35
        versionCode = 7
        versionName = "0.7.12"
    }
    signingConfigs {
        create("release") {
            if (hasAndroidSigning) {
                storeFile = file(androidKeystore!!)
                storePassword = androidStorePassword
                keyAlias = androidKeyAlias
                keyPassword = androidKeyPassword
            }
        }
    }
    buildTypes {
        getByName("release") {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            if (hasAndroidSigning) signingConfig = signingConfigs.getByName("release")
        }
    }
    buildFeatures { compose = true }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    sourceSets["test"].resources.srcDir(rootProject.file("../../protocol/fixtures"))
}
kotlin { compilerOptions { jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17) } }

dependencies {
    implementation("io.github.webrtc-sdk:android:125.6422.07")
    implementation("androidx.activity:activity-compose:1.10.1")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.8.7")
    implementation("androidx.compose.material3:material3:1.3.2")
    implementation("androidx.compose.material:material-icons-core:1.7.8")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.10.2")
    implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.8.1")
    testImplementation("junit:junit:4.13.2")
}
