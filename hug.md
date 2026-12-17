# دليل النشر الكامل على Hugging Face Docker Spaces + Playit.gg (`hug.md`)
# Complete Hugging Face Docker Spaces & Playit.gg Deployment Guide (`hug.md`)

هذا الملف يحتوي على كل ما تحتاجه لتشغيل **Hardened & Ultra-Light Minecraft Panel v15** على **Hugging Face Spaces (Docker SDK)** مع سحب الكود تلقائياً من مستودع **GitHub عام (Public Repository)**، وربط التخزين الدائم (**Persistent Storage / Storage Bucket**)، وفتح البورت عبر **Playit.gg**.

This guide provides everything required to deploy **Hardened & Ultra-Light Minecraft Panel v15** on **Hugging Face Spaces (Docker SDK)** by pulling directly from your **public GitHub repository**, mounting **Persistent Storage (`/data`)**, and exposing the Minecraft server via **Playit.gg**.

---

## ملخص التطويرات والتحسينات في الإصدار v15 | What Was Upgraded & Fixed in v15

### بالعربية
1. **أخف وأسرع برمجياً (Ultra-Light Architecture)**:
   - استبدال خادم التطوير الثقيل بخادم الإنتاج متعدد الخيوط **`Waitress`** مع أخذ قراءات المعالج والرام (`cgroup v1/v2`) في الخلفية كل ثانيتين دون أي تجميد للوحة التحكم.
   - تحديث سجل الكونسول بنظام **التحديث التزايدي (`since=lastLogId`)** بدلاً من إرسال آلاف الأسطر في كل ثانية، مع رسوم SVG خفيفة جداً بدون أي مكتبات ثقيلة.
2. **حماية شاملة وإصلاح الثغرات (Bug Fixes & Hardening)**:
   - **حماية ملفاتك على Storage Bucket**: إضافة قفل مزامنة ذكي (`_hydrated` + `RLock` + Diff-Sync) يمنع مسح ملفات `/data` نهائياً إذا لم تكتمل القراءة الأولية، ولا ينسخ إلا الملفات التي تغيّرت فعلياً بكتابة ذرية (Atomic Write).
   - **توافق كامل مع نافذة Hugging Face**: نظام كوكيز ذكي (`AdaptiveCookieSessionInterface`) يفعّل `SameSite=None; Secure` تلقائياً داخل إطار HTTPS الخاص بـ Hugging Face حتى لا يخرجك من تسجيل الدخول، ويعمل بـ `SameSite=Lax` على الشبكة المحلية.
   - **حماية أمنية متكاملة**: حماية ضد CSRF و XSS و Path Traversal و SSRF (فحص روابط تحميل المودات `!installmod` والتأكد من ترويسة `PK` الخاصة بملفات `.jar`)، ومنع حقن الأوامر في الكونسول.
   - **نسخ احتياطي حي وآمن (Coordinated Live Backups)**: إيقاف الحفظ المؤقت (`save-off` ثم `save-all flush`) أثناء ضغط العالم مع تجاهل `session.lock` ثم إعادة `save-on` تلقائياً والاحتفاظ بآخر 3 نسخ.
   - **إدارة ذكية لـ Java و Playit**: تحديد حجم رام الجافا تلقائياً (~65% من رام الحاوية الفعلية)، وإيقاف عمليات ماينكرافت المحددة فقط عبر `psutil` بدلاً من `pkill -9 java` العشوائي، مع التقاط عنوان Playit تلقائياً (`.joinmc.link` / `.ply.gg`).
   - **واجهة ثنائية اللغة (عربي RTL / إنجليزي LTR)** فورية تشمل الكونسول، مدير المودات، إعدادات `server.properties`، مدير الملفات والمحرر النصي، النسخ الاحتياطية، تقارير الكراش، وخريطة Dynmap.

### In English
- **Ultra-Light Production Engine**: Multi-threaded `waitress` WSGI server, non-blocking 2s background `psutil` + `cgroup` RAM/CPU sampler, incremental console log polling (`?since=id`), and zero-dependency SVG sparklines.
- **Guarded Persistent Storage Sync**: `_hydrated` + `RLock` mtime/size diff-sync ensures an unhydrated `/app/mc_ram` directory can never wipe `/data`, while heavy folders (`world`, `mods`, `backups`, `crash-reports`, `logs`) stay directly on persistent disk.
- **HF Spaces Iframe-Compatible Sessions & Security**: Adaptive HTTPS `SameSite=None; Secure` cookies, strict CSRF tokens, DNS-verified SSRF protection on mod URL downloads, symlink-safe path sanitization, and `textContent` zero-XSS console rendering.

---

## 1. ملف `Dockerfile` لسحب المشروع من مستودع GitHub عام | Production `Dockerfile` (Clones Public GitHub Repo)

ضع هذا الملف باسم **`Dockerfile`** في مستودع الـ **Hugging Face Space** الخاص بك.  
> **مهم جداً / Important:** استبدل رابط `REPO_URL` برابط مستودعك العام على GitHub (أو مرّره عبر Build Arguments).

Place this exact file named **`Dockerfile`** in the root of your **Hugging Face Space** repository. Replace `REPO_URL` with your public GitHub repository URL:

```dockerfile
FROM python:3.11-slim

# Prevent interactive prompts and ensure instant Python stdout logging
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=7860 \
    DATA_DIR=/data \
    HOME=/home/user

# 1. Install core utilities, Git, Java 21 (OpenJDK 21 / Temurin 21 fallback), and Playit.gg agent
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gnupg \
        git \
        procps \
        unzip \
    && if apt-cache show openjdk-21-jre-headless >/dev/null 2>&1; then \
        apt-get install -y --no-install-recommends openjdk-21-jre-headless; \
    else \
        mkdir -p /etc/apt/keyrings && \
        curl -fsSL https://packages.adoptium.net/artifactory/api/gpg/key/public \
            | gpg --dearmor -o /etc/apt/keyrings/adoptium.gpg && \
        echo "deb [signed-by=/etc/apt/keyrings/adoptium.gpg] https://packages.adoptium.net/artifactory/deb $(. /etc/os-release && echo ${VERSION_CODENAME}) main" \
            > /etc/apt/sources.list.d/adoptium.list && \
        apt-get update && \
        apt-get install -y --no-install-recommends temurin-21-jre; \
    fi \
    && mkdir -p /etc/apt/keyrings \
    && curl -SsL https://playit-cloud.github.io/ppa/key.gpg \
        | gpg --dearmor -o /etc/apt/keyrings/playit.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/playit.gpg] https://playit-cloud.github.io/ppa/data ./" \
        > /etc/apt/sources.list.d/playit-cloud.list \
    && apt-get update \
    && (apt-get install -y --no-install-recommends playit || \
        (ARCH="$(dpkg --print-architecture)" && \
         PLAYIT_URL="https://github.com/playit-cloud/playit-agent/releases/latest/download/playit-linux-amd64" && \
         if [ "$ARCH" = "arm64" ]; then PLAYIT_URL="https://github.com/playit-cloud/playit-agent/releases/latest/download/playit-linux-aarch64"; fi && \
         curl -fsSL "$PLAYIT_URL" -o /usr/local/bin/playit && chmod +x /usr/local/bin/playit)) \
    && rm -rf /var/lib/apt/lists/*

# 2. Create non-root user (UID 1000) required by Hugging Face Spaces
RUN useradd -m -u 1000 -s /bin/bash user

# 3. Clone your PUBLIC GitHub repository into /app
# Change REPO_URL below to your public GitHub repository URL.
# Bump CACHE_BUST (e.g., "2", "3", or a date) whenever you want HF Docker build to pull new GitHub commits!
ARG REPO_URL="https://github.com/YOUR_USERNAME/YOUR_PUBLIC_MINECRAFT_PANEL_REPO.git"
ARG REPO_BRANCH="main"
ARG CACHE_BUST="1"

RUN echo "Cloning ${REPO_URL} (branch: ${REPO_BRANCH}, cache_bust: ${CACHE_BUST})" \
    && rm -rf /app \
    && git clone --depth 1 --branch "${REPO_BRANCH}" "${REPO_URL}" /app \
    && rm -rf /app/.git

WORKDIR /app

# 4. Install Python production dependencies (Flask, Waitress, psutil, requests, Werkzeug)
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /app/requirements.txt

# 5. Prepare persistent /data mountpoint & fast runtime /app/mc_ram directory with UID 1000 ownership
RUN mkdir -p /data /app/mc_ram \
    && chown -R 1000:1000 /app /data /home/user

USER 1000

EXPOSE 7860

CMD ["python", "app.py"]
```

### كيف تجعل Hugging Face يسحب أحدث تعديل من GitHub؟ | How to Pull New Commits from GitHub
- لأن Docker يحفظ الكاش (`Docker layer cache`)، إذا رفعت تحديثاً جديداً على مستودع GitHub وأردت من Hugging Face سحبه:
  1. إما أن تغيّر قيمة `ARG CACHE_BUST="1"` في `Dockerfile` داخل السبيس إلى `"2"` (أو تاريخ اليوم) وتحفظ الملف.
  2. أو من إعدادات السبيس في Hugging Face اضغط **Settings -> Factory reboot**.

---

## 2. ترويسة `README.md` الخاصة بـ Hugging Face Space | HF Space `README.md` YAML Metadata

في مستودع الـ **Hugging Face Space** نفسه (وليس شرطاً مستودع GitHub)، يجب أن يبدأ ملف `README.md` ببلوك الـ YAML التالي حتى يتعرف Hugging Face على أنه **Docker Space** ويعمل على البورت `7860`:

In your **Hugging Face Space** repository, ensure the top of `README.md` starts with this YAML frontmatter block:

```yaml
---
title: Minecraft Fabric Panel v15
emoji: ⛏️
colorFrom: green
colorTo: blue
sdk: docker
app_port: 7860
pinned: false
---
```

---

## 3. إعداد التخزين الدائم (`/data`) على Hugging Face | Persistent Storage & Storage Bucket (`/data`)

### بالعربية
1. افتح صفحة السبيس على Hugging Face ثم اذهب إلى **Settings -> Persistent Storage** (أو اربط الـ Storage Bucket الخاص بالسبيس على المسار `/data`).
2. يقوم النظام تلقائياً بقراءة المتغير `DATA_DIR` (الافتراضي `/data`) وينشئ أو يستخدم المجلد المتوافق مع بياناتك السابقة:
   - `/data/minecraft_data/world` — عالم السيرفر (يبقى مباشرة على القرص الدائم دون استهلاك الرام).
   - `/data/minecraft_data/mods` — ملفات المودات (`.jar`).
   - `/data/minecraft_data/backups` — النسخ الاحتياطية المضغوطة (`.zip`، يحتفظ بآخر 3 نسخ تلقائياً).
   - `/data/minecraft_data/config` — إعدادات المودات (مثل WorldEdit و Dynmap) وتتم مزامنتها ذرياً مع `/app/mc_ram/config` كل 60 ثانية وعند الإيقاف.
   - `/data/minecraft_data/crash-reports` — تقارير الأعطال.
   - `/data/.panel_secret` — مفتاح تشفير الجلسات (يتم توليده تلقائياً بصلاحيات `0600` إذا لم تحدد `FLASK_SECRET`).
3. **ملاحظة مهمة**: إذا لم يكن `/data` مفعّلاً أثناء التجربة المحلية، يتراجع النظام تلقائياً وبأمان إلى `./data/minecraft_data`.

### In English
1. In your Hugging Face Space **Settings -> Persistent Storage**, enable persistent disk / storage bucket mounted at `/data`.
2. The panel automatically preserves 100% backward compatibility with `/data/minecraft_data/`:
   - Heavy directories (`world/`, `mods/`, `backups/`, `crash-reports/`, `logs/`) reside directly on `/data/minecraft_data` so multi-gigabyte worlds never exhaust container RAM.
   - Lightweight configs (`server.properties`, `ops.json`, `whitelist.json`, `config/*`) run inside `/app/mc_ram` for ultra-fast I/O and diff-sync atomically back to `/data/minecraft_data` every 60 seconds and on clean shutdown.
   - Guarded `_hydrated` state guarantees `/data` is **never** overwritten by an empty runtime directory during boot or build restarts.

---

## 4. جدول المتغيرات السرية والبيئية | Secrets & Environment Variables Reference

من صفحة السبيس اذهب إلى **Settings -> Variables and secrets**:
- أضف المفاتيح الحساسة تحت قسم **Secrets** (مثل `PANEL_PASS` و `PLAYIT_SECRET` و `FLASK_SECRET`).
- أضف الإعدادات العادية تحت قسم **Variables** (مثل `PLAYIT_IP` و `FABRIC_MC_VERSION`).

Configure these in **Space Settings -> Variables and secrets**:

| الاسم / Variable | النوع / Type | القيمة الافتراضية / Default | الشرح بالعربية / English Description |
| :--- | :---: | :---: | :--- |
| `PANEL_PASS` | **Secret** | `2938` (مع تحذير أمني) | **مهم جداً:** كلمة مرور الدخول للوحة التحكم. غيّرها فوراً لكلمة مرور قوية.<br>**Critical:** Dashboard admin login password. Set a strong secret immediately. |
| `FLASK_SECRET` | **Secret** | توليد تلقائي في `/data/.panel_secret` | مفتاح توقيع كوكيز الجلسة و CSRF (يفضل سلسلة عشوائية من 64 حرفاً، أو اتركه ليُحفظ تلقائياً في `/data`).<br>32-byte hex session signing secret (auto-generated & persisted if unset). |
| `PLAYIT_SECRET` | **Secret** | *(فارغ / disabled)* | المفتاح السري لوكيل نفق **Playit.gg** لفتح بورت السيرفر بدون فتح بورتات في الراوتر أو السبيس.<br>Your Playit.gg agent secret key (`playit --secret ...`). |
| `PLAYIT_IP` | Variable | كشف تلقائي من مخرجات Playit | عنوان الدخول للسيرفر (مثل `example.joinmc.link`). إن تركته فارغاً سيلتقطه النظام تلقائياً من سجل Playit.<br>Optional public tunnel address override; auto-detected (`.joinmc.link` / `.ply.gg`) when unset. |
| `JAVA_XMS` | Variable | تلقائي (`512M`–`2048M`) | الحد الأدنى لرام جافا (مثال: `2G` أو `1024M`).<br>Optional initial JVM heap size override (e.g. `2G`). |
| `JAVA_XMX` | Variable | تلقائي (~65% من رام الحاوية) | الحد الأقصى لرام جافا (مثال: `10G` لسبيس برام 16GB). يُحسب تلقائياً بأمان إذا تُرك فارغاً.<br>Optional max JVM heap size override (~65% of container cgroup RAM by default). |
| `DATA_DIR` | Variable | `/data` | مسار التخزين الدائم للسبيس (يتراجع تلقائياً إلى `./data` عند التشغيل المحلي).<br>Base persistent storage mount path (`/data` on HF Spaces). |
| `PORT` | Variable | `7860` | بورت واجهة الويب الخاصة بلوحة التحكم (يجب أن يطابق `app_port: 7860`).<br>HTTP port for the web control panel. |
| `FABRIC_MC_VERSION` | Variable | `1.21.1` | إصدار ماينكرافت الذي يثبته Fabric تلقائياً عند أول تشغيل.<br>Target Minecraft version installed by Fabric Installer. |
| `FABRIC_LOADER_VERSION` | Variable | `0.16.9` | إصدار محمّل المودات Fabric Loader.<br>Target Fabric Loader version. |
| `FABRIC_INSTALLER_VERSION` | Variable | `1.0.1` | إصدار أداة تثبيت Fabric الرسمية.<br>Fabric Installer JAR version fetched from `maven.fabricmc.net`. |
| `AUTO_START_MC` | Variable | `1` | تشغيل سيرفر ماينكرافت تلقائياً عند إقلاع السبيس (`1` للتفعيل، `0` للإيقاف اليدوي).<br>Auto-launch Minecraft server on container boot (`1` = true, `0` = manual). |
| `AUTO_BACKUP_INTERVAL_HOURS` | Variable | `6` | الفترة الزمنية بالساعات بين النسخ الاحتياطية التلقائية للعالم.<br>Interval in hours between scheduled automatic world backups. |

---

## 5. خطوات إعداد نفق Playit.gg خطوة بخطوة | Step-by-Step Playit.gg Tunnel Setup

بما أن Hugging Face Spaces تسمح فقط بمرور HTTP على البورت `7860` ولا تفتح بورت TCP مباشر لماينكرافت (`25565`)، يعمل **Playit.gg** من داخل الحاوية لفتح نفق مجاني وسريع للاعبين:

Because Hugging Face Spaces only expose HTTP traffic on port `7860`, **Playit.gg** establishes an outbound TCP tunnel from inside the container directly to local Minecraft port `25565`:

### الخطوة 1: إنشاء وكيل (Agent Secret Key) في Playit.gg
1. سجّل دخولك في موقع [https://playit.gg](https://playit.gg) وانتقل إلى لوحة التحكم (**Dashboard -> Agents**).
2. اضغط على **Add Agent** واختر **Docker / Linux (Manual Secret / Self-Hosted)**.
3. سيمنحك الموقع كود سري طويل (**Agent Secret Key** أو رابط مطالبة Claim Code إذا أنشأته من جهازك عبر `playit setup`).
   - **الطريقة الأسهل**: من قسم Agents أنشئ Agent جديد لـ Linux/Docker وانسخ الـ **Secret Key** المكوّن من حروف وأرقام (سداسي عشري).

### الخطوة 2: إنشاء نفق Minecraft Java (`127.0.0.1:25565`)
1. داخل موقع Playit.gg اذهب إلى **Tunnels -> Add Tunnel**.
2. اختر نوع النفق: **Minecraft Java** (بروتوكول TCP).
3. اربط النفق بالـ Agent الذي أنشأته، وتأكد أن العنوان المحلي داخل الحاوية هو:
   - **Local Address:** `127.0.0.1`
   - **Local Port:** `25565`
4. بعد الحفظ سيعطيك Playit.gg عنوان دخول دائم للاعبين مثل:
   - `something-random.joinmc.link` أو `147.185.221.x:xxxxx` (أو `.ply.gg`).

### الخطوة 3: وضع المفتاح في Hugging Face Secrets
1. اذهب إلى إعدادات السبيس في Hugging Face: **Settings -> Variables and secrets**.
2. اضغط **New secret**:
   - `Name`: `PLAYIT_SECRET`
   - `Value`: الصق المفتاح السري الخاص بـ Playit.
3. *(اختياري)* اضغط **New variable**:
   - `Name`: `PLAYIT_IP`
   - `Value`: ضع عنوان النفق مثل `your-server.joinmc.link` ليظهر دائماً في أعلى لوحة التحكم لنسخه بضغطة زر (وإن لم تضعه سيقوم النظام بقراءته تلقائياً من مخرجات Playit عند الاتصال).

---

## 6. أوامر الكونسول السحرية وخريطة Dynmap | Magic Console Commands & Dynmap Tips

يمكنك كتابة أوامر ماينكرافت العادية مباشرة في شريط الكونسول (بدون `/`، مثل `op Steve` أو `whitelist add Alex` أو `time set day`)، بالإضافة إلى الأوامر الخاصة بلوحة التحكم:

| الأمر / Command | الوظيفة بالعربية / Function in English |
| :--- | :--- |
| `!installmod <https://.../mod.jar>` | تحميل مود `.jar` مباشرة من رابط عام آمن (مثل Modrinth CDN) مع فحص الحماية وحفظه ذرياً في مجلد `mods/`.<br>Downloads & verifies a `.jar` mod directly into `mods/` (restart server to apply). |
| `!sync` | مزامنة فورية لملفات الإعدادات بين الرام (`/app/mc_ram`) والتخزين الدائم (`/data/minecraft_data`).<br>Triggers an immediate guarded config diff-sync between runtime RAM and persistent disk. |
| `!resetworld` | مسح العالم الحالي لإنشاء عالم جديد (يشترط إيقاف السيرفر أولاً لحماية البيانات).<br>Deletes `world/` cleanly when the server is stopped so a fresh world generates on next start. |
| `!clearbackups` | حذف جميع النسخ الاحتياطية القديمة لتحرير مساحة التخزين.<br>Deletes all `.zip` archives inside `backups/` and reports freed disk space. |

### تشغيل الخريطة الحية (Dynmap Live Map)
- ارفع مود **Dynmap** المتوافق مع Fabric وإصدار ماينكرافت من تبويب **المودات (Mods)** ثم أعد تشغيل السيرفر.
- افتراضيًا يعمل Dynmap داخلياً على `127.0.0.1:8123`، وتقوم اللوحة بتمريره بأمان خلف تسجيل الدخول عبر تبويب **الخريطة الحية (Live Map)** (`/map`) دون الحاجة لفتح أي بورت إضافي!