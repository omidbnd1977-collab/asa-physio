# لایه ۰۵ — انتشار و مسیر بازگشت

## انتشار Production برای RC-4 (مسیر مجاز فعلی)

برای RC-4 (هشدار پیامکی ثبت‌نام بیمار با migration `0024`، به‌همراه visit-documents `0023` و خط خدماتی `SMS_SENDER=9981800104`)، مسیرهای عمومی زیر **غیرمجاز** هستند و نباید روی Production اجرا شوند:

- `make deploy ENV=production`
- `ops/deploy.sh production`

آن مسیرها migration نامحدود، prune روی `releases/`، و فرض‌های SMS/systemd ناسازگار با پین دارند.
Staging/drill همچنان می‌تواند از `ops/deploy.sh` استفاده کند؛ Production این RC فقط از مسیر پین زیر.

**پین RC-3 قبلی روی Production دست‌نخورده می‌ماند** تا باندل RC-4 صریحاً extract و با تأیید Deploy اجرا شود. این tooling، ENV زنده و `SMS_IR_ALLOWED_KINDS` را بازنویسی نمی‌کند؛ `admin_patient_registered` تا تأیید جدا روی allowlist، در sink محلی `logged` می‌ماند.

### جداسازی APP_SHA و SCRIPT_SHA (الگوی امن RC-1، مقادیر RC-4)

- **کد برنامه (APP_SHA):** دقیقاً `84ccf9d12df401403ad4ab3ab27cf00731ec9a0e`  
  (شامل `admin_patient_registered`، migration `0024`، و تمام محتویات پین RC-3؛ داخل خود APP_SHA ثابت‌های tooling هنوز پین RC-3 را نام می‌برند)
- **ابزار Deploy (SCRIPT_SHA):** commit tooling پین RC-4 که `ops/deploy_production_pin.sh` را با allowlist `0018…0024` و `EXPECTED_MIG_COUNT=24` و `REQUIRED_SHA` برابر همین APP_SHA دارد. باید **descendant** از APP_SHA باشد.
- پین اسکریپت هر migration خارج از allowlist را fail-closed رد می‌کند؛ `0024` برای RC-4 **داخل** allowlist و STAGE الزامی است.

اگر `git show 84ccf9d1` روی VPS خطای `bad object` داد، فقط objectها را بیاورید (**بدون** checkout/reset/clean/pull روی tree زنده):

```bash
cd /opt/asa-physio
git fetch origin <rc4-branch-or-main>
git cat-file -t 84ccf9d12df401403ad4ab3ab27cf00731ec9a0e
git cat-file -t <SCRIPT_SHA>
```

سپس **بدون عوض کردن HEAD با checkout**:

```bash
# 1) استخراج ابزار Deploy از SCRIPT_SHA — HEAD اپ عوض نمی‌شود
export APP_REPO=/opt/asa-physio
export PIN_BUNDLE_DIR=/opt/asa-physio-pin-bundle
export SCRIPT_SHA=<rc4-pin-tooling-commit>
git -C "$APP_REPO" show "$SCRIPT_SHA:ops/extract_production_pin_bundle.sh" \
  | APP_REPO="$APP_REPO" PIN_BUNDLE_DIR="$PIN_BUNDLE_DIR" SCRIPT_SHA="$SCRIPT_SHA" bash

# 2) Deploy را از bundle بیرونی اجرا کنید (git archive → stage → verify → install)
CONFIRM_PRODUCTION=YES \
APP_REPO=/opt/asa-physio \
SCRIPT_SOURCE_SHA="$SCRIPT_SHA" \
  bash /opt/asa-physio-pin-bundle/deploy_production_pin.sh
```

### نصب زنده (systemd WorkingDirectory)

`asa-physio.service` از `WorkingDirectory=/opt/asa-physio` و `uvicorn api.main:app` اجرا می‌شود. پین RC-4:

1. **Snapshot اولیه (قبل از هر جایگزینی):** از چهار مسیر زنده `api/`، `migrations/`، `public/`، `build_static.py` یک `releases/pre-rc3-live-<stamp>-<head>/` می‌سازد با `SCHEMA_MIGRATIONS=<PRE_MIG>` (باید `23` یا `24` باشد)، `GIT_SHA`/`HEAD_SHA` واقعی، و `DIRTY_COUNT`/`DIRTY_STATUS` — بدون تغییر فایل زنده. این همان **initial rollback target** است.
2. payload را از `APP_SHA` با `git archive` در `data/.pin-stage-<id>/` می‌سازد (بدون `git checkout`).
3. `public/` را داخل stage می‌سازد و checksum migrationهای `0018`…`0024`، وجود `api/visit_docs.py`، و نماد `admin_patient_registered` در `api/sms.py` را ثابت می‌کند.
4. **`ruff` + `pytest` فقط داخل stage** اجرا می‌شوند؛ تا موفقیت آن‌ها هیچ مسیر زنده‌ای جایگزین نمی‌شود. شکست stage → abort بدون نصب.
5. snapshot RC-4 را در `releases/<id>/` می‌نویسد (`SCHEMA_MIGRATIONS=24`).
6. مسیرهای زنده + فایل‌های واقعیِ خارج از payload را صریحاً در `data/local-preserve-<id>/` نگه می‌دارد (`__pycache__`/`*.pyc` در verify نادیده؛ فایل ناشناخته بی‌صدا حذف نمی‌شود).
7. فقط این‌ها را در مسیر اصلی نصب می‌کند: `api/`، `migrations/`، `public/`، `build_static.py`.
8. پس از `verify-live-install`: migrate allowlist `0018…0024` → **فقط** `systemctl restart asa-physio` →
   `wait-live-health` (حداکثر ۴۰ تلاش × ۰.۵s برای `readyz` + migrations=24 + `healthz` + `/booking`).
9. شکست هر مرحلهٔ پس از شروع نصب → rollback کد به `pre-rc3-live-…` (بدون DB restore).
   اگر نصب rollback موفق باشد ولی health بعد از restart timeout شود، پیام جدا
   (`exit=10`) است و نباید با شکست نصب اشتباه گرفته شود.

`data/` (جز backup/preserve/stage)، `.env*`، backupها و سایر فایل‌های بیرون از چهار مسیر نصب دست‌نخورده می‌مانند؛ `git reset/clean/checkout/pull` اجرا نمی‌شود.

اسکریپت Deploy با `git hash-object` ثابت می‌کند فایل‌های باندل
(`deploy_production_pin.sh` + `production_pin_guards.py` + `rollback.sh`) همان blobهای
`SCRIPT_SOURCE_SHA` هستند. Rollback خودکار/دستی Production باید از همین باندل باشد، نه از
`/opt/asa-physio/ops/rollback.sh`. قبل از هر تغییر،
SHAی HEAD، تعداد مسیرهای dirty، و وضعیت سرویس `asa-physio` ثبت می‌شود.

**دو سطح جدا برای SMS/notify (fail-closed):**

1. **سرویس live (systemd + EnvironmentFile)** — `assert-sms` /
   `assert_live_service_settings`: باید
   `SMS_PROVIDER=smsir`، `REMINDER_BACKGROUND=1`،
   `SMS_SENDER=9981800104`، و
   `NOTIFY_PROVIDER` ∈ `{webhook, smsir}` باشد (`file` و `telegram` رد می‌شوند).
   Deploy پین این مقادیر parent/systemd را عوض نمی‌کند.
   خواندن تنظیمات فقط‌خواندنی است (در صورت نیاز `sudo -n cat`؛ بدون
   `chmod`/`chown` و بدون نمایش Secret).
2. **فرزند migrate** — فقط overlay موقتی روی subprocess:
   `NOTIFY_PROVIDER=webhook`، `SMS_PROVIDER=webhook`، `REMINDER_BACKGROUND=0`
   (`PIN_MIGRATE_SAFE_ENV`). هرگز به unit یا `.env` نوشته نمی‌شود.

Restore DB بدون مجوز جدا انجام نمی‌شود.

### RC-3 (تاریخی — پین قبلی Production)

پین قبلی APP_SHA=`1bc68c85922835440ac99b30513da96636bceab0` با allowlist `0018…0023` و
`EXPECTED_MIG_COUNT=23` بود. این مقادیر روی Production تا Deploy تأییدشدهٔ RC-4 معتبر می‌مانند؛
دستورهای RC-3 را دوباره روی Production اجرا نکنید مگر برای بازیابی اضطراری با طرح جدا.

### RC-2 (تاریخی)

پین قبلی APP_SHA=`7db56b68d74a330650bb1fad7c03dfccfaae2c16` با allowlist `0018…0022` و
`EXPECTED_MIG_COUNT=22` بود و `0023` را از STAGE حذف می‌کرد.

### RC-1 (تاریخی)

پین قبلی APP_SHA=`39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635` با allowlist فقط `0018,0019` و
`EXPECTED_MIG_COUNT=19` بود.

## بازگشت کد پس از RC-4

از **باندل خارجی SCRIPT_SHA** استفاده کنید (نه `ops/rollback.sh` داخل APP_REPO):

```bash
export APP_REPO=/opt/asa-physio
export PIN_BUNDLE_DIR=/opt/asa-physio-pin-bundle
export SCRIPT_SHA=<rc4-pin-tooling-commit>

# اگر باندل را ندارید، دوباره extract کنید (HEAD اپ عوض نمی‌شود):
git -C "$APP_REPO" show "$SCRIPT_SHA:ops/extract_production_pin_bundle.sh" \
  | APP_REPO="$APP_REPO" PIN_BUNDLE_DIR="$PIN_BUNDLE_DIR" SCRIPT_SHA="$SCRIPT_SHA" bash

# به snapshot قبل از نصب RC-4 (معمولاً schema 23):
ENVNAME=production EXPECTED_SCHEMA=23 FORBID_GIT_SHA= \
APP_REPO="$APP_REPO" \
GUARDS_PY="$PIN_BUNDLE_DIR/production_pin_guards.py" \
REQUIRE_BUNDLE_GUARDS=1 \
  bash "$PIN_BUNDLE_DIR/rollback.sh" pre-rc3-live-<stamp>-<head>

# به release موفق RC-4 (schema 24):
ENVNAME=production EXPECTED_SCHEMA=24 FORBID_GIT_SHA= \
APP_REPO="$APP_REPO" \
GUARDS_PY="$PIN_BUNDLE_DIR/production_pin_guards.py" \
REQUIRE_BUNDLE_GUARDS=1 \
  bash "$PIN_BUNDLE_DIR/rollback.sh" <rc4-release-id>
```

روی Production، rollback باندل:

- با `APP_REPO` و `GUARDS_PY` صریح روی `/opt/asa-physio` کار می‌کند
- مسیرهای زنده را قبل از جایگزینی در `data/local-preserve-rollback-<stamp>/` نگه می‌دارد
- `api/` + `migrations/` + `public/` + `build_static.py` را از `releases/<id>/` نصب می‌کند
- با `systemctl restart asa-physio` ری‌استارت می‌کند (نه `ops/serve.sh`)
- فقط releaseهایی با `SCHEMA_MIGRATIONS` برابر `EXPECTED_SCHEMA` را می‌پذیرد
- اگر `readyz`/`healthz` بعد از rollback شکست بخورد، اسکریپت با خطا خارج می‌شود (DB restore نمی‌شود)
- دیتابیس را restore نمی‌کند

`CURRENT_RELEASE` نسخه‌ی فعال را دارد. مسیر پین Releaseهای قدیمی را prune نمی‌کند.

Break-glass (فقط با تأیید صریح): `FORCE_INCOMPATIBLE_ROLLBACK=YES` گارد schema/GIT_SHA را رد می‌کند.

### سازگاری rollback (مهم)

- بازگشت کد، **migration را برنمی‌گرداند**. بعد از اعمال `0024`، kind/index مربوط به `admin_patient_registered` روی DB می‌ماند حتی اگر کد به snapshot قبل از نصب برگردد.
- **Rollback امن مفروض برای کد:** `pre-rc3-live-…` با `SCHEMA_MIGRATIONS=23` (قبل از migrate RC-4) یا release RC-4 با `SCHEMA_MIGRATIONS=24`.
- **Rollback به کد RC-3 (`1bc68c85…`) پس از migrateی `0024`:** معمولاً بی‌خطر است اگر کد قدیمی kind جدید را نادیده بگیرد؛ با این حال مسیر رسمی همان باندل RC-4 و snapshotهای `pre-rc3-live` / release RC-4 است.
- **Rollback به کد RC-1 پس از migrateهای RC-2/RC-3/RC-4 امن فرض نمی‌شود** مگر با اثبات سازگاری جدا یا restore DB از backup پیش از migrate با مجوز جدا.
- اگر `readyz` بعد از restart شکست خورد: پین با `bash $PIN_BUNDLE_DIR/rollback.sh` به `pre-rc3-live-…` برمی‌گردد؛ اگر خود rollback یا health بعد از آن شکست بخورد، deploy با خطا می‌ایستد (بدون DB restore).

## این مسیر واقعاً استفاده شده است

تمرین ۲۰۲۶/۱۰/۰۱، محیط drill روی پورت ۸۰۹۹:

```
# release 3 با یک رگرسیون عمدی منتشر شد
$ ops/deploy.sh drill
✔ deployed 20261001T070751Z-e4b85ba to drill
$ curl /api/healthz
{"marker":"RELEASE-3-REGRESSION","ok":true,"version":"1.1.0-BAD",...}   ← رگرسیون روی هواست

# بازگشت
$ ENVNAME=drill ops/rollback.sh
```
