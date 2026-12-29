plugins {
    id("com.android.application")
    id("com.chaquo.python")
}

// -Pabi=x86_64 builds for the CI emulator; phones use arm64-v8a.
val abi = (findProperty("abi") as String?) ?: "arm64-v8a"
// curl_cffi is an optional third HTTP client; CI falls back to -PwithCurl=false if it cannot be installed.
val withCurl = (findProperty("withCurl") as String?) == "true"

android {
    namespace = "com.webscrap.app"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.webscrap.app"
        minSdk = 24
        targetSdk = 35
        // Rises with every CI build so an update is never seen as a downgrade.
        versionCode = System.getenv("GITHUB_RUN_NUMBER")?.toInt() ?: 1
        versionName = "1.3.0"
        ndk { abiFilters += abi }
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }

    signingConfigs {
        // A sideload key kept in the repository so every build installs over the previous one.
        create("sideload") {
            storeFile = file("sideload.keystore")
            storePassword = "android"
            keyAlias = "webscrap"
            keyPassword = "android"
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("sideload")
        }
        debug {
            signingConfig = signingConfigs.getByName("sideload")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    // Proxy engines are executables shipped as native libraries; they must be unpacked to be run.
    packaging { jniLibs { useLegacyPackaging = true } }

    lint { checkReleaseBuilds = false }
}

chaquopy {
    defaultConfig {
        version = "3.13"
        pip {
            install("-r", "requirements.txt")
            // The wheel is prepared by scripts/curl_wheel.py, which explains why.
            if (withCurl) fileTree("wheels") { include("curl_cffi-*.whl") }.forEach { install("wheels/${it.name}") }
        }
        extractPackages("trafilatura", "justext", "dateparser", "dateparser_data", "tld", "courlan", "certifi", "babel")
    }
}

dependencies {
    implementation("androidx.activity:activity:1.10.1")
    implementation("androidx.core:core:1.16.0")
    implementation("androidx.webkit:webkit:1.14.0")
    implementation("androidx.localbroadcastmanager:localbroadcastmanager:1.1.0")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("com.squareup.okhttp3:okhttp-brotli:4.12.0")
    implementation("info.guardianproject:tor-android:0.4.9.6")
    implementation("info.guardianproject:jtorctl:0.4.5.7")

    androidTestImplementation("androidx.test.ext:junit:1.2.1")
    androidTestImplementation("androidx.test:runner:1.6.2")
    androidTestImplementation("androidx.test:core:1.6.1")
}
