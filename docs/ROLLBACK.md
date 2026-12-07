# لایه ۰۵ — انتشار و مسیر بازگشت

## انتشار Production برای RC-2 (مسیر مجاز فعلی)

برای RC-2 (catch-up اسکیمای SMS تا migration `0022`، **بدون** `0023` مدارک مراجعه)، مسیرهای عمومی زیر **غیرمجاز** هستند و نباید روی Production اجرا شوند:

- `make deploy ENV=production`
- `ops/deploy.sh production`

آن مسیرها migration نامحدود، prune روی `releases/`، و فرض‌های SMS/systemd ناسازگار با پین دارند.
Staging/drill همچنان می‌تواند از `ops/deploy.sh` استفاده کند؛ Production این RC فقط از مسیر پین زیر.

### جداسازی APP_SHA و SCRIPT_SHA (الگوی امن RC-1، مقادیر RC-2)

- **کد برنامه (APP_SHA):** دقیقاً `7db56b68d74a330650bb1fad7c03dfccfaae2c16`  
  (شامل migrationهای `0020`…`0022`؛ **فاقد** `0023_appointment_documents.sql`؛ tip فعلی `main` پس از جمعهٔ بسته‌شدهٔ هفتگی)
- **ابزار Deploy (SCRIPT_SHA):** commit tooling پین RC-2 که `ops/deploy_production_pin.sh` را با allowlist `0018…0022` و `EXPECTED_MIG_COUNT=22` و `REQUIRED_SHA` برابر همین APP_SHA دارد. باید **descendant** از APP_SHA باشد.
- پین اسکریپت هر migration خارج از allowlist (از جمله `0023` اگر در tree ظاهر شود) را fail-closed رد می‌کند.

اگر `git show 7db56b68` روی VPS خطای `bad object` داد، اول objectها را بیاورید:

```bash
cd /opt/asa-physio
git fetch origin main
# و/یا fetch commit tooling پین RC-2 اگر هنوز روی main نیست
git cat-file -t 7db56b68d74a330650bb1fad7c03dfccfaae2c16
git cat-file -t <SCRIPT_SHA>
```

سپس **بدون مخلوط کردن treeها**:

```bash
# 1) استخراج ابزار Deploy از SCRIPT_SHA — HEAD اپ عوض نمی‌شود
export APP_REPO=/opt/asa-physio
export PIN_BUNDLE_DIR=/opt/asa-physio-pin-bundle
export SCRIPT_SHA=<rc2-pin-tooling-commit>
git -C "$APP_REPO" show "$SCRIPT_SHA:ops/extract_production_pin_bundle.sh" \
  | APP_REPO="$APP_REPO" PIN_BUNDLE_DIR="$PIN_BUNDLE_DIR" SCRIPT_SHA="$SCRIPT_SHA" bash

# 2) tree اپ را روی APP_SHA بگذارید (نه reset --hard؛ checkout detached کافی است)
git -C "$APP_REPO" checkout --detach 7db56b68d74a330650bb1fad7c03dfccfaae2c16

# 3) Deploy را از bundle بیرونی اجرا کنید
CONFIRM_PRODUCTION=YES \
APP_REPO=/opt/asa-physio \
SCRIPT_SOURCE_SHA="$SCRIPT_SHA" \
  bash /opt/asa-physio-pin-bundle/deploy_production_pin.sh
```

اسکریپت Deploy با `git hash-object` ثابت می‌کند فایل‌های باندل (اسکریپت +
`production_pin_guards.py`) همان blobهای `SCRIPT_SOURCE_SHA` هستند، و `HEAD` اپ باید
دقیقاً `7db56b68…` و working tree تمیز باشد. قبل از هر تغییر، SHAی HEAD و وضعیت سرویس
`asa-physio` ثبت و چاپ می‌شود. فقط migrationهای `0018`…`0022` (checksum-pinned)،
backup تأییدشده، و `systemctl restart asa-physio`. ایمنی SMS از فایل unit +
`EnvironmentFile`ها ثابت می‌شود (`SMS_PROVIDER=webhook`، `NOTIFY_PROVIDER=webhook`،
`REMINDER_BACKGROUND=0`)؛ در غیر این صورت انتشار متوقف می‌شود. کپی Release fail-closed
است و این مسیر Releaseهای قبلی را حذف نمی‌کند. Restore DB بدون مجوز جدا انجام نمی‌شود.

### RC-1 (تاریخی)

پین قبلی APP_SHA=`39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635` با allowlist فقط `0018,0019` و
`EXPECTED_MIG_COUNT=19` بود. برای انتشار جدید از RC-2 استفاده کنید؛ دستورهای RC-1 را
دوباره روی Production اجرا نکنید مگر برای بازیابی اضطراری با طرح جدا.

## بازگشت کد پس از RC-2

```bash
make rollback                   # به نسخه‌ی قبلی ثبت‌شده در releases/
ops/rollback.sh <release-id>    # به یک نسخه‌ی مشخص
```

`CURRENT_RELEASE` نسخه‌ی فعال را دارد. مسیر پین Releaseهای قدیمی را prune نمی‌کند.

### سازگاری rollback (مهم)

- بازگشت کد، **migration را برنمی‌گرداند**. بعد از اعمال `0020`…`0022`، اسکیما روی ۲۲ می‌ماند.
- **Rollback امن مفروض:** فقط به یک `releases/<id>` که از **همین نسل اسکیما (۲۲ / APP_SHA RC-2)** ساخته شده باشد (مثلاً snapshot همان Deploy یا release هم‌خانواده).
- **Rollback به کد RC-1 (`39bfa4d3…`) پس از migrateهای RC-2 امن فرض نمی‌شود** مگر با اثبات سازگاری جدا (ستون `live_eligible`، وضعیت `uncertain`، ایندکس SMS، ستون `cost_events.reference`). بدون آن اثبات، فقط restore DB از backup پیش از migrate با مجوز جدا مجاز است.
- اگر `readyz` بعد از restart شکست خورد: ابتدا rollback به release RC-2 قبلی؛ DB restore فقط با تأیید صریح و توقف دستی سرویس (`docs/BACKUP-RESTORE.md`).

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
rolling back: 20261001T070751Z-e4b85ba -> 20261001T070724Z-4f924e8
started drill on :8099 pid=10477
✔ rolled back to 20261001T070724Z-4f924e8
rollback took 3050 ms

$ curl /api/healthz
{"ok":true,"version":"1.1.0-BAD",...}                                   ← رگرسیون رفت
$ grep -c RELEASE-3 api/main.py
0
```

| سنجه | مقدار |
|---|---|
| **زمان بازگشت اندازه‌گیری‌شده** | **۳٫۰۵ ثانیه** |
| تأیید | رشته‌ی رگرسیون هم از پاسخ API و هم از کد روی دیسک حذف شد |
| داده‌ی از دست رفته | صفر — بازگشت فقط کد را برمی‌گرداند، نه پایگاه‌داده را |

## نکته‌ی مهم درباره‌ی migrationها
بازگشت کد، **migration را برنمی‌گرداند**. چون migrationها فقط رو به جلو هستند،
هر تغییر اسکیما باید با نسخه‌ی قبلی کد هم سازگار باشد (افزودن ستون nullable،
نه حذف یا تغییر نام). اگر مجبور به تغییر شکستنی شدید، آن را به دو انتشار بشکنید:
۱) ستون جدید را اضافه و پر کنید، ۲) در انتشار بعدی ستون قدیمی را حذف کنید.

## یک چیزی که این تمرین پیدا کرد
اولین اجرای `ops/deploy.sh` شکست خورد، چون تست‌ها `DB_PATH` را از محیط انتشار
به ارث می‌بردند و می‌توانستند پایگاه‌داده‌ی واقعی را پاک کنند. برطرف شد
(کامیت `4f924e8`): `tests/conftest.py` حالا محیط را **تحمیل** می‌کند نه پیشنهاد،
`ops/deploy.sh` تست‌ها را با `env -u` اجرا می‌کند، و
`test_suite_cannot_touch_a_real_db` نگهبان آن است.
